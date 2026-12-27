"""Read-only native placement for a shared host on two managed Clos Fabrics."""
from collections import defaultdict
from dataclasses import dataclass

import yaml
from django.core.exceptions import ValidationError
from django.utils.text import slugify

from dcim.models import Cable, Device, Interface

from ..models.topology_planning import GenerationState, PlanServerClass, PlanServerNIC, PlanSwitchClass
from .port_allocator import PortAllocatorV2, PortSlot
from .rack_policy import require_pooled_plan
from .yaml_generator import generate_yaml_for_plan


SHAPE = (
    'Native export requires two managed Clos scopes, each with one server leaf, '
    'two spines and one link to each spine. Use one shared server with two '
    'unbundled NICs, sequential zones and default device names.'
)
DRIFT = 'Generated inventory differs from the design. Check device membership and cable endpoints.'
STALE = 'Generation is missing, busy or out of sync. Complete device generation and reopen this form.'


def _require(condition, message=SHAPE):
    if not condition:
        raise ValidationError(message)


def native_scopes(switches):
    """Cheap eligibility check for the plan page. Validate again at download."""
    roles = defaultdict(list)
    for switch in switches:
        if (not switch.fabric_name or switch.fabric_class != 'managed'
                or switch.hedgehog_role not in ('server-leaf', 'spine')
                or switch.topology_mode != 'spine-leaf' or switch.groups or switch.redundancy_type):
            return []
        roles[switch.fabric_name].append((switch.hedgehog_role, switch.effective_quantity))
    if len(roles) != 2 or any(sorted(group) != [('server-leaf', 1), ('spine', 2)]
                              for group in roles.values()):
        return []
    return sorted(roles)


def current_generation(plan):
    require_pooled_plan(plan)
    state = getattr(plan, 'generation_state', None)
    _require(state and state.status == 'generated' and state.sync_display_state() == 'in_sync', STALE)
    return state.pk


@dataclass
class _Design:
    server: str
    host: PlanServerClass
    members: dict[str, PlanSwitchClass]
    links: dict[tuple[str, str], tuple[str, PlanServerNIC | None]]
    slots: dict[str, PortSlot]


def _expected_wiring(plan, placement) -> _Design:
    """Derive expected endpoints from the saved design, independently of the cables."""
    switches = list(plan.switch_classes.select_related('device_type_extension').prefetch_related('port_zones__breakout_option'))
    _require(native_scopes(switches) == sorted(placement))
    hosts = list(plan.server_classes.all())
    _require(len(hosts) == 1 and hosts[0].quantity == 1)
    host = hosts[0]
    server = slugify(host.server_class_id) + '-001'
    links = list(host.connections.select_related('nic'))
    _require(len(links) == 2 and len({link.nic_id for link in links}) == 2
             and {link.nic_id for link in links} == set(host.nics.values_list('pk', flat=True)))
    members = {}
    expected = {}
    slots = {}
    allocator = PortAllocatorV2()
    for scope in placement:
        group = {sw.hedgehog_role: sw for sw in switches if sw.fabric_name == scope}
        leaf, spine = group['server-leaf'], group['spine']
        leaf_name = slugify(leaf.switch_class_id) + '-01'
        members[leaf_name] = leaf
        zones = list(leaf.port_zones.all()) + list(spine.port_zones.all())
        _require(all(z.allocation_strategy == 'sequential' and not z.peer_zone_id for z in zones))
        _require(sorted(z.zone_type for z in leaf.port_zones.all()) == ['server', 'uplink']
                 and [z.zone_type for z in spine.port_zones.all()] == ['fabric'])
        by_kind = {z.zone_type: z for z in zones}
        down, up, fabric = (by_kind[k] for k in ('server', 'uplink', 'fabric'))
        _require(leaf.uplink_ports_per_switch == 2 and allocator.capacity_for_zone(up) == 2)
        attached = [link for link in links if link.target_zone_id == down.pk]
        _require(len(attached) == 1)
        link = attached[0]
        _require(link.hedgehog_conn_type == 'unbundled' and link.distribution == 'same-switch'
                 and link.ports_per_connection == 1 and link.port_index == 0)
        _require(all(z.breakout_option for z in zones)
                 and down.breakout_option.logical_speed == link.speed
                 and up.breakout_option.logical_speed == fabric.breakout_option.logical_speed,
                 'Specify matching breakout speeds on the server, uplink and spine zones.')
        host_port = f'{server}/{link.nic.nic_id}-port0'
        slot, = allocator.allocate(leaf_name, down, 1)
        switch_port = f'{leaf_name}/{slot.name}'
        slots[switch_port] = slot
        expected[host_port, switch_port] = (scope, link.nic)
        for index, uplink in enumerate(allocator.allocate(leaf_name, up, 2), 1):
            _require(uplink.physical_port != slot.physical_port)
            name = f'{slugify(spine.switch_class_id)}-{index:02d}'
            members[name] = spine
            port, = allocator.allocate(name, fabric, 1)
            a, b = f'{leaf_name}/{uplink.name}', f'{name}/{port.name}'
            slots[a], slots[b] = uplink, port
            expected[a, b] = (scope, None)
    _require(len(members) == 6 and server not in members and len(expected) == 6 and len(slots) == 10)
    return _Design(server, host, members, expected, slots)


def _check_inventory(plan, design):
    """Reject omitted inventory, foreign terminations and plausible but misplaced cables."""
    server, host, members = design.server, design.host, design.members
    devices = list(Device.objects.select_related('role').filter(custom_field_data__hedgehog_plan_id=str(plan.pk)))
    _require(len(devices) == 7 and {d.name for d in devices} == {*members, server}, DRIFT)
    for device in devices:
        cf = device.custom_field_data
        if device.name == server:
            _require(cf.get('hedgehog_class') == host.server_class_id
                     and device.role.slug == 'server' and device.device_type_id == host.server_device_type_id, DRIFT)
        else:
            sw = members[device.name]
            _require(cf.get('hedgehog_class') == sw.switch_class_id
                     and cf.get('hedgehog_fabric_class') == 'managed'
                     and cf.get('hedgehog_fabric') == sw.fabric_name
                     and cf.get('hedgehog_role') == sw.hedgehog_role
                     and device.role.slug == ('spine' if sw.hedgehog_role == 'spine' else 'leaf')
                     and device.device_type_id == sw.device_type_extension.device_type_id, DRIFT)

    cable_ids = set(Cable.objects.filter(custom_field_data__hedgehog_plan_id=str(plan.pk))
                    .values_list('pk', flat=True))
    ports = {}
    for iface in Interface.objects.filter(device__in=devices, cable__isnull=False).select_related(
        'device', 'module__module_bay'
    ):
        ports[f'{iface.device.name}/{iface.name}'] = iface
    _require(len(ports) == 12 and set(ports) == {p for pair in design.links for p in pair}, DRIFT)
    _require(len(cable_ids) == 6 and cable_ids == {p.cable_id for p in ports.values()}, DRIFT)
    for endpoint, slot in design.slots.items():
        cf = ports[endpoint].custom_field_data
        _require(cf.get('hedgehog_physical_port') == slot.physical_port
                 and cf.get('hedgehog_breakout_index') == slot.breakout_index, DRIFT)
    for (a, b), (_, nic) in design.links.items():
        _require(ports[a].cable_id == ports[b].cable_id, DRIFT)
        if nic:
            module = ports[a].module
            _require(module and module.module_bay.name == nic.nic_id
                     and module.device_id == ports[a].device_id and module.module_type_id == nic.module_type_id, DRIFT)


def _resource(kind, name, **spec):
    group = 'vpc' if kind == 'IPv4Namespace' else 'wiring'
    return {
        'apiVersion': f'{group}.githedgehog.com/v1beta1', 'kind': kind,
        'metadata': {'name': name, 'namespace': 'default'}, 'spec': spec,
    }


def _context(data):
    yield _resource('VLANNamespace', data['vlan'], ranges=[{'from': data['start'], 'to': data['end']}])
    for target in data['placement'].values():
        yield _resource(
            'Fabric', target['fabric'], leafASNStart=target['leaf_start'], leafASNEnd=target['leaf_end'],
            domains={target['domain']: {'spineASN': target['spine'], 'gatewayASN': target['gateway']}},
        )
        yield _resource('IPv4Namespace', target['ipv4'], topology={'fabric': target['fabric']},
                        subnets=[str(target['subnet'])])


def native_wiring(plan, data):
    """Place the existing full-plan export. Only replace its two legacy namespace defaults."""
    require_pooled_plan(plan)
    placement = data['placement']
    design = _expected_wiring(plan, placement)
    _check_inventory(plan, design)
    server, members, expected = design.server, design.members, design.links.copy()
    documents = list(_context(data))
    remaining = set(members)
    defaults = [
        _resource('VLANNamespace', 'default', ranges=[{'from': 1000, 'to': 2999}]),
        _resource('IPv4Namespace', 'default', subnets=['10.0.0.0/16']),
    ]
    seen = set()
    for doc in yaml.safe_load_all(generate_yaml_for_plan(plan)):
        if doc in defaults:
            defaults.remove(doc)
            continue
        kind, name, spec = doc['kind'], doc['metadata']['name'], doc['spec']
        _require(doc['metadata']['namespace'] == 'default' and (kind, name) not in seen, DRIFT)
        seen.add((kind, name))
        if kind == 'Switch':
            _require(name in remaining and 'topology' not in spec and 'vlanNamespaces' not in spec
                     and not spec.get('groups') and not spec.get('redundancy'), DRIFT)
            remaining.remove(name)
            switch = members[name]
            _require(spec['role'] == switch.hedgehog_role, DRIFT)
            target = placement[switch.fabric_name]
            spec.update(topology={'fabric': target['fabric'], 'domains': [target['domain']]},
                        vlanNamespaces=[data['vlan']])
        elif kind == 'Server':
            _require(name == server, DRIFT)
        elif kind == 'Connection':
            if set(spec) == {'unbundled'}:
                link = spec['unbundled']['link']
                pair = link['server']['port'], link['switch']['port']
            else:
                _require(set(spec) == {'fabric'} and len(spec['fabric']['links']) == 1, DRIFT)
                link = spec['fabric']['links'][0]
                pair = link['leaf']['port'], link['spine']['port']
            _require(pair in expected, DRIFT)
            scope, nic = expected.pop(pair)
            _require(('unbundled' in spec) == bool(nic), DRIFT)
            spec['topology'] = {'fabric': placement[scope]['fabric']}
        else:
            raise ValidationError(SHAPE)
        documents.append(doc)
    _require(not defaults and not remaining and not expected and ('Server', server) in seen, DRIFT)
    state = GenerationState.objects.filter(plan=plan, pk=data['generation'], status='generated').first()
    _require(state and state.sync_display_state() == 'in_sync', STALE)
    return yaml.safe_dump_all(documents, explicit_start=True, sort_keys=False)
