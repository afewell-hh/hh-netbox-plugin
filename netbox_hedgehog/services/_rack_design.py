"""Private V1 comparison against a freshly resolved native one-local draft.

No generation, public status or inventory authority. Multiple reads here are
not a concurrency fence. Admission and commit still need their own locks.
"""
from dataclasses import asdict
import re
from string import Formatter

from dcim.models import DeviceType, InterfaceTemplate, ModuleType
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db.models import Q
from django.db.models.deletion import get_candidate_relations_to_delete

from netbox_hedgehog.models.topology_planning import (
    BreakoutOption, DeviceTypeExtension, PlanMeshLink, PlanServerConnection, PlanServerNIC,
    SwitchPortZone, TopologyPlan,
)
from netbox_hedgehog.utils.snapshot_builder import build_plan_snapshot

from ._rack_manifest import _encoded, _native_json
from .device_generator import DeviceGenerator, inventory_template
from .nic_cage_layout import has_layout
from .port_specification import PortSpecification
from .rack_calculation import _NATIVE, resolve_rack_plan
from .rack_policy import local_connections


def _rows(query, fields):
    return list(query.order_by('pk').values('id', *fields.split()))


def _order(port):
    # Match the NIC index resolver. Tied natural keys are ambiguous.
    return (port['device_type_id'] or 0, port['module_type_id'] or 0,
            tuple(int(p) if p.isdigit() else p.lower() for p in re.split(r'(\d+)', port['name'])))


def _inputs(plan):
    servers = plan.server_classes.all()
    switches = plan.switch_classes.all()
    nics = PlanServerNIC.objects.filter(server_class__plan=plan)
    zones = SwitchPortZone.objects.filter(switch_class__plan=plan)
    profiles = DeviceTypeExtension.objects.filter(pk__in=switches.values('device_type_extension_id'))
    devices = DeviceType.objects.filter(Q(pk__in=servers.values('server_device_type_id'))
                                        | Q(pk__in=profiles.values('device_type_id')))
    modules = ModuleType.objects.filter(pk__in=nics.values('module_type_id'))
    ports = InterfaceTemplate.objects.filter(Q(device_type__in=devices) | Q(module_type__in=modules))
    types = _rows(devices, 'model manufacturer_id u_height')
    for row in types:
        row['u_height'] = str(row['u_height'])
    naming = {}
    for category in ('server', 'rack', 'leaf', 'spine'):
        template = inventory_template(plan, category)
        naming[category] = None if template is None else dict(
            id=template.pk, plan_id=template.plan_id, pattern=template.pattern,
        )
    unsupported = {}
    for owners in (devices, modules):
        for rel in get_candidate_relations_to_delete(owners.model._meta):
            child = rel.related_model
            if child is not InterfaceTemplate and child.__name__.endswith('Template'):
                ids = child._base_manager.filter(**{rel.field.name + '__in': owners}).order_by('pk')
                if found := list(ids.values_list('pk', flat=True)):
                    unsupported[child._meta.label + '.' + rel.field.name] = found
    return dict(
        plan_id=plan.pk, site_slug=DeviceGenerator.DEFAULT_SITE_SLUG, rack_height=42, naming=naming,
        servers=_rows(servers, 'plan_id server_class_id category server_device_type_id quantity gpus_per_server '
                               'place_in_racks servers_per_rack membership_only'),
        nics=_rows(nics, 'server_class_id nic_id module_type_id'),
        connections=_rows(PlanServerConnection.objects.filter(server_class__plan=plan),
                          'server_class_id connection_id nic_id port_index ports_per_connection hedgehog_conn_type '
                          'distribution rack_policy target_zone_id speed rail port_type transceiver_module_type_id'),
        switches=_rows(switches, 'plan_id switch_class_id fabric_name fabric_class hedgehog_role '
                       'device_type_extension_id uplink_ports_per_switch mclag_pair override_quantity '
                       'topology_mode groups redundancy_type redundancy_group'),
        zones=_rows(zones, 'switch_class_id zone_name zone_type port_spec breakout_option_id allocation_strategy '
                    'allocation_order priority transceiver_module_type_id peer_zone_id'),
        modes=_rows(BreakoutOption.objects.filter(pk__in=zones.values('breakout_option_id')),
                    'breakout_id from_speed logical_ports logical_speed'),
        profiles=_rows(profiles, 'device_type_id hedgehog_profile_name supported_breakouts hedgehog_roles '
                       'native_speed mclag_capable uplink_ports'),
        devices=types, modules=_rows(modules, 'model manufacturer_id'),
        templates=_rows(ports, 'device_type_id module_type_id name label type enabled mgmt_only '
                         'bridge_id poe_mode poe_type rf_role'),
        other_templates=unsupported, cages=[m.pk for m in modules.order_by('pk') if has_layout(m)],
        mesh=_rows(PlanMeshLink.objects.filter(plan=plan), 'plan_id'),
        domains=_rows(plan.mclag_domains.all(), 'plan_id'),
    )


def _strings(values):
    return (type(values) is list and all(type(v) is str and v.strip() for v in values)
            and len(values) == len(set(values)))


def _supported(data):
    if any(data[key] for key in ('mesh', 'domains', 'other_templates', 'cages')):
        return False
    if any(row['transceiver_module_type_id'] for row in data['connections'] + data['zones']):
        return False
    if any(row['allocation_order'] is not None for row in data['zones']):
        return False
    if any(row['groups'] != [] for row in data['switches']):
        return False
    for row in data['profiles']:
        if not _strings(row['supported_breakouts']) or not _strings(row['hedgehog_roles']):
            return False
    for template in data['naming'].values():
        if template:
            for _, field, spec, _ in Formatter().parse(template['pattern']):
                if field is not None and (not field.isidentifier() or '{' in spec):
                    return False
    # Keep the complete PK-ordered evidence if a non-decimal digit
    # passes isdigit() but cannot be converted by the NIC resolver.
    try:
        ordered = sorted(data['templates'], key=_order)
    except ValueError:
        return False
    data['templates'] = ordered
    hosts = {row['server_device_type_id'] for row in data['servers']}
    seen = set()
    for port in data['templates']:
        key = _order(port)
        if (key in seen or port['device_type_id'] in hosts or not port['enabled'] or port['bridge_id']
                or not port['name'].strip() or set('{}') & set(port['name'])
                or bool(port['module_type_id']) == bool(port['device_type_id'])):
            return False
        seen.add(key)
    return True


def _layout(data, result):
    """Enumerate installed templates, including unused cards and non-eligible ports."""
    profiles = {p['id']: p['device_type_id'] for p in data['profiles']}
    switches = {s['switch_class_id']: profiles[s['device_type_extension_id']] for s in data['switches']}
    owners = {s['id']: switches[s['switch_class_id']] for s in data['switches']}
    rates = {m['id']: m['logical_speed'] for m in data['modes']}
    media = {(p['device_type_id'], p['name']): p['type'] for p in data['templates'] if p['device_type_id']}
    for zone in data['zones']:
        owner = owners[zone['switch_class_id']]
        rate = rates[zone['breakout_option_id']]
        for number in PortSpecification(zone['port_spec']).parse():
            if media.get((owner, f'E1/{number}')) != _NATIVE[rate]:
                raise ValidationError('Missing or incompatible zone template.')

    mounts, ports, links = [], {}, []
    for device in result.placements:
        if '/' in device.name:
            raise ValidationError('Ambiguous endpoint.')
        mounts.append([device.name, device.rack, device.position, device.face])
        if device.category == 'server':
            slots = [(n['nic_id'], n['module_type_id'], None) for n in data['nics']]
        else:
            slots = [(None, None, switches[device.class_id])]
        for slot, module, model in slots:
            templates = [t for t in data['templates'] if (t['module_type_id'], t['device_type_id']) == (module, model)]
            if not templates or (module and not slot.strip()):
                raise ValidationError('Missing native ports.')
            for template in templates:
                name = template['name']
                if module:
                    name = f'{slot}-{name}'
                key = f'{device.name}/{name}'
                if key in ports or len(name) > 64:
                    raise ValidationError('Ambiguous interface.')
                ports[key] = [template['type'], slot, module]
    free = set(ports)
    for pair in result.links:
        link = [f'{end.name}/{end.interface}' for end in pair]
        for key in link:
            if key not in free:
                raise ValidationError('Missing or reused terminal.')
            free.remove(key)
        links.append(link)
    return dict(version=1, mounts=mounts, links=links, ports=ports, free=sorted(free))


def project(plan_id):
    """Blank exposes the ordinary snapshot only. Invalid never carries a layout."""
    inputs = {}

    def invalid(*errors):
        return dict(kind='invalid', inputs=inputs, errors=list(errors))

    if type(plan_id) is not int or not 0 < plan_id < 2**63:
        return invalid('rack_local_missing_input')
    try:
        plan = TopologyPlan.objects.get(pk=plan_id)
        if not local_connections(plan).exists():
            return dict(kind='pooled', snapshot=build_plan_snapshot(plan))
        inputs = _inputs(plan)
        if not _supported(inputs):
            return invalid('rack_local_unsupported')
        result = resolve_rack_plan(plan)
        if result.errors:
            return invalid(*(e['code'] for e in result.errors))
        layout = _layout(inputs, result)
        snapshot = build_plan_snapshot(plan)
        snapshot.pop('rack_policy_drafts')
        for row in snapshot['switch_classes']:
            row['effective_quantity'] = result.summary[row['switch_class_id']]['effective']
        snapshot['rack_local_v1'] = dict(
            version=1, plan_id=plan_id, inputs=inputs, summary=result.summary,
            racks=[dict(asdict(r), host_positions=list(r.host_positions)) for r in result.racks],
            placements=[asdict(p) for p in result.placements],
            links=[[asdict(end) for end in pair] for pair in result.links], layout=layout,
        )
        if not _native_json(snapshot):
            return invalid('rack_local_unsupported')
        return dict(kind='local', snapshot=snapshot)
    except (ObjectDoesNotExist, ValidationError, ValueError, KeyError, OverflowError):
        return invalid('rack_local_invalid_input')


def matches(plan_id, saved):
    """Compare only a saved V1 design snapshot with the fresh local design.

    Both sides retain source and destination order. Never pass a projection
    reconstructed from cable sides. Physical peers use _matches_layout.
    """
    if not _native_json(saved):
        return False
    current = project(plan_id)
    return current['kind'] == 'local' and _encoded(current['snapshot']) == _encoded(saved)
