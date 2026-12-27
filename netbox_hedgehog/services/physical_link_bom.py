"""Read-only physical link quantities, separate from device/module quantities.

Declarations describe modeling intent, not procurement or optical interoperability.
The classifier is data-only; live model access is confined to collect_plan_links.
"""
from __future__ import annotations

import csv
import io
import re
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class LinkBOMItem:
    cable_id: int
    fabric: str
    link_class: str
    a_device: str
    a_interface: str
    b_device: str
    b_interface: str
    classification: str
    medium: str
    connector_a: str
    connector_b: str
    additional_assembly_quantity: int | None
    represented_module_ids: tuple
    reason: str


_ASSEMBLIES = frozenset({'DAC', 'ACC', 'AOC'})


def _text(value):
    return value.strip() if isinstance(value, str) else ''


def interface_speed_gbps(interface_type):
    match = re.match(r'^(\d+)g', interface_type, re.IGNORECASE)
    return int(match[1]) if match else None


def resolve_cage(interface_name, *, nic_slot=None, template_names=(), layout_ports=None):
    """Generator naming rules, shared by the live collector and data-only checks.

    layout_ports are the native parser's validated (cage, logical_lane) pairs.
    None means the legacy one-cage-per-template path, never an invalid map.
    """
    if nic_slot is not None:
        names = [f'{nic_slot}-{name}' for name in template_names]
        if interface_name not in names:
            return None, None, 'unknown_nic_interface'
        index = names.index(interface_name)
        if layout_ports is None:
            return f'cage-{index}', 0, ''
        return layout_ports[index][0], layout_ports[index][1], ''
    parts = interface_name.split('/')
    if len(parts) >= 3:
        if not parts[-1].isdigit():
            return None, None, 'unknown_switch_lane'
        return '/'.join(parts[:-1]), int(parts[-1]) - 1, ''
    return interface_name, 0, ''


def _declaration(endpoint):
    """One connector for THIS logical lane; never use interface form factor."""
    if endpoint.get('error'):
        return None, endpoint['error']
    attrs = endpoint.get('attributes') or {}
    if not isinstance(attrs, dict):
        return None, 'unknown_optic_attributes'
    # A malformed present declaration is not an omitted declaration.
    if 'breakout_topology' in attrs and not isinstance(attrs['breakout_topology'], str):
        return None, 'invalid_breakout_type'
    medium = _text(attrs.get('medium'))
    assembly = _text(attrs.get('cable_assembly_type'))
    if assembly in _ASSEMBLIES or medium in _ASSEMBLIES:
        kind = assembly if assembly in _ASSEMBLIES else medium
        if (medium in _ASSEMBLIES and medium != kind) or (medium in {'SMF', 'MMF'} and kind in {'DAC', 'ACC'}):
            return None, 'conflicting_assembly_declaration'
        mode = _text(attrs.get('breakout_topology'))
        if mode and not re.fullmatch(r'1x\d+g', mode, re.IGNORECASE):
            return None, 'unsupported_integrated_assembly_breakout'
        if endpoint.get('lane', 0) != 0:
            return None, 'unsupported_integrated_assembly_lane'
        if mode and int(re.fullmatch(r'1x(\d+)g', mode, re.IGNORECASE)[1]) != endpoint.get('speed_gbps'):
            return None, 'declared_speed_mismatch'
        return (kind, 'integrated', kind), ''
    if medium not in {'SMF', 'MMF'}:
        return None, 'unknown_medium'
    connector = _text(attrs.get('connector'))
    mode = _text(attrs.get('breakout_topology'))
    match = re.fullmatch(r'(\d+)x(\d+)g', mode, re.IGNORECASE) if mode else None
    if mode and not match:
        return None, 'unknown_breakout'
    count = int(match[1]) if match else 1
    lane = endpoint.get('lane', 0)
    if type(lane) is not int or not 0 <= lane < count:
        return None, 'unknown_connector_lane'
    if match and endpoint.get('speed_gbps') != int(match[2]):
        return None, 'declared_speed_mismatch'
    # Explicit dual connector + matching two-lane mode, not a DR8 label guess.
    if connector == 'Dual MPO-12' and count == 2:
        connector = 'MPO-12'
    elif count != 1 or connector not in {'MPO-12', 'MPO-16', 'LC', 'SC'}:
        return None, 'unknown_connector_breakout'
    return (medium, connector, ''), ''


def classify_link(cable_id, fabric, link_class, a, b, included_module_ids=()):
    """A link always has one identity, including unknown or conflicting media."""
    da, ea = _declaration(a)
    db, eb = _declaration(b)
    status, reason, qty, represented = 'unclassified', ea or eb, None, ()
    medium, ca, cb = '', '', ''
    if da and db:
        if da[0] != db[0] or da[2] != db[2]:
            reason = 'conflicting_endpoint_media'
        elif da[1] != db[1]:
            reason = 'unknown_connector_adapter'
        elif a.get('speed_gbps') is None or a.get('speed_gbps') != b.get('speed_gbps'):
            reason = 'unknown_or_conflicting_link_speed'
        else:
            medium, ca, cb = da[0], da[1], db[1]
            if da[2]:
                represented = tuple(sorted({e.get('module_id') for e in (a, b)} & set(included_module_ids)))
                if len(represented) > 1:
                    reason = 'multiple_existing_assembly_modules'
                else:
                    status, reason, qty = 'integrated_assembly', '', 0 if represented else 1
            else:
                status, reason, qty = 'declared_fiber', '', 1
    if not fabric:
        status, reason, qty = 'unclassified', reason or 'unknown_or_conflicting_fabric', None
    return LinkBOMItem(
        cable_id, fabric, link_class, a.get('device', ''), a.get('interface', ''),
        b.get('device', ''), b.get('interface', ''), status, medium, ca, cb,
        qty, represented, reason,
    )


def group_links(items):
    """Group quantities with their original Cable IDs for reconciliation."""
    groups = {}
    for item in items:
        key = (item.fabric, item.link_class, item.classification, item.medium,
               item.connector_a, item.connector_b, item.reason)
        if key not in groups:
            groups[key] = {name: getattr(item, name) for name in (
                'fabric', 'link_class', 'classification', 'medium', 'connector_a', 'connector_b', 'reason')}
            groups[key].update(quantity=0, additional_assembly_quantity=0, cable_ids=[], represented_module_ids=set())
        row = groups[key]
        row['quantity'] += 1
        row['cable_ids'].append(item.cable_id)
        row['represented_module_ids'].update(item.represented_module_ids)
        if item.additional_assembly_quantity is None:
            row['additional_assembly_quantity'] = None
        elif row['additional_assembly_quantity'] is not None:
            row['additional_assembly_quantity'] += item.additional_assembly_quantity
    result = []
    for key in sorted(groups):
        row = groups[key]
        row['cable_ids'].sort()
        row['represented_module_ids'] = sorted(row['represented_module_ids'])
        result.append(row)
    return result


def render_links_csv(items):
    """One row per physical cable. Existing module CSV layouts are unchanged."""
    fields = list(LinkBOMItem.__dataclass_fields__)
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=fields, lineterminator='\n')
    writer.writeheader()
    for item in sorted(items, key=lambda x: x.cable_id):
        row = asdict(item)
        row['represented_module_ids'] = ';'.join(str(x) for x in item.represented_module_ids)
        writer.writerow(row)
    return out.getvalue()


def collect_plan_links(plan, included_module_ids):
    """Collect actual plan Cable identities; never mutate or backfill cable.type.

    Query plan-scoped inventory in batches. The cached native NIC parser owns
    cage-layout validation; absent mappings retain the generator's legacy cages.
    This resolves placement, not optical interoperability or model qualification.
    """
    from dcim.models import Cable, CableTermination, Device, Interface, Module
    from django.core.exceptions import ValidationError
    from django.contrib.contenttypes.models import ContentType
    from netbox_hedgehog.services.nic_cage_layout import _ordered_templates, parse_layout

    from .rack_policy import require_pooled_plan

    require_pooled_plan(plan)
    plan_key = str(plan.pk)
    devices = {d.pk: d for d in Device.objects.filter(custom_field_data__hedgehog_plan_id=plan_key).select_related('role')}
    modules = list(Module.objects.filter(device_id__in=devices).select_related('module_bay', 'module_type', 'module_type__profile'))
    by_id = {m.pk: m for m in modules}
    by_bay = {}
    for m in modules:
        bay = m.module_bay
        by_bay.setdefault((m.device_id, bay.module_id, bay.name), []).append(m)
    layouts = {}
    templates = {}

    def endpoint(iface):
        d = devices.get(iface.device_id)
        base = {'device': d.name if d else '', 'interface': iface.name}
        if d is None:
            return dict(base, error='endpoint_outside_plan')
        speed = interface_speed_gbps(iface.type)
        base.update(speed_gbps=speed, lane=0)
        if iface.module_id:
            nic = by_id.get(iface.module_id)
            if nic is None or nic.device_id != d.pk or nic.module_bay.module_id is not None or nic.module_bay.parent_id is not None:
                return dict(base, error='unknown_nic_owner')
            type_id = nic.module_type_id
            if type_id not in layouts:
                try:
                    layouts[type_id] = parse_layout(nic.module_type)
                except ValidationError:
                    layouts[type_id] = 'invalid'
                templates[type_id] = _ordered_templates(nic.module_type)
            layout = layouts[type_id]
            if layout == 'invalid':
                return dict(base, error='invalid_nic_cage_layout')
            port_pairs = [(p.cage, p.logical_lane) for p in layout.ports] if layout else None
            cage, lane, error = resolve_cage(iface.name, nic_slot=nic.module_bay.name,
                template_names=[t.name for t in templates[type_id]], layout_ports=port_pairs)
            if error:
                return dict(base, error=error)
            candidates = by_bay.get((d.pk, nic.pk, cage), [])
            candidates = [m for m in candidates if m.module_bay.parent_id == nic.module_bay_id] if layout else candidates
            base['lane'] = lane
        else:
            if d.role.slug == 'server':
                return dict(base, error='unmapped_host_interface')
            cage, lane, error = resolve_cage(iface.name)
            if error:
                return dict(base, error=error)
            base['lane'] = lane
            candidates = by_bay.get((d.pk, None, cage), [])
        if len(candidates) != 1:
            return dict(base, error='missing_or_ambiguous_optic')
        optic = candidates[0]
        return dict(base, module_id=optic.pk, attributes=optic.module_type.attribute_data or {})

    cables = list(Cable.objects.filter(custom_field_data__hedgehog_plan_id=plan_key).order_by('pk'))
    interface_ct = ContentType.objects.get_for_model(Interface).pk
    terms = {}
    interface_ids = set()
    for row in CableTermination.objects.filter(cable_id__in=[c.pk for c in cables]):
        terms.setdefault((row.cable_id, row.cable_end), []).append(row)
        if row.termination_type_id == interface_ct:
            interface_ids.add(row.termination_id)
    interfaces = Interface.objects.in_bulk(interface_ids)
    items = []
    for cable in cables:
        ends = [terms.get((cable.pk, s), []) for s in ('A', 'B')]
        if any(len(v) != 1 or v[0].termination_type_id != interface_ct or v[0].termination_id not in interfaces for v in ends):
            a = b = {'error': 'unsupported_cable_terminations'}
            items.append(classify_link(cable.pk, '', 'unknown', a, b, included_module_ids))
            continue
        ai, bi = (interfaces[v[0].termination_id] for v in ends)
        ds = [devices.get(i.device_id) for i in (ai, bi)]
        switch_ds = [d for d in ds if d is not None and d.role.slug != 'server']
        fabrics = {(d.custom_field_data or {}).get('hedgehog_fabric') for d in switch_ds}
        fabric = next(iter(fabrics)) if len(fabrics) == 1 and None not in fabrics else ''
        link_class = 'switch-switch' if len(switch_ds) == 2 else 'host-switch' if len(switch_ds) == 1 else 'host-host'
        items.append(classify_link(cable.pk, fabric, link_class, endpoint(ai), endpoint(bi), included_module_ids))
    return tuple(items)
