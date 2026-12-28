"""Resolve one-local drafts without creating inventory, defaults, jobs or snapshots.

This first scope admits one positioned server class, one access connection
per dedicated native leaf class and one spine class per managed Clos. Only
the selected IPMI row is rack-constrained. Other rows use same-switch groups.
"""
import re
from dataclasses import dataclass
from math import ceil

from dcim.models import InterfaceTemplate, Rack
from django.core.exceptions import ValidationError
from django.db import connection, transaction

from netbox_hedgehog.models.topology_planning import (
    PlanServerConnection, PlanSwitchClass, SwitchPortZone,
)
from netbox_hedgehog.utils.topology_calculations import calculate_switch_quantity

from .device_generator import DeviceGenerator, inventory_template, render_inventory_name
from .port_specification import PortSpecification
from .rack_policy import local_connections


@dataclass(frozen=True)
class RackDemand:
    index: int
    rack: str
    leaf: str
    demand: int
    capacity: int
    host_positions: tuple

    @property
    def free(self):
        return self.capacity - self.demand


@dataclass(frozen=True)
class Placement:
    category: str
    class_id: str
    ordinal: int
    name: str
    fabric: str = ''
    rack_index: int | None = None
    rack: str | None = None
    position: int | None = None
    face: str | None = None

    @property
    def location(self):
        return f'{self.rack} U{self.position} {self.face}' if self.rack is not None else 'Unmounted'


@dataclass(frozen=True)
class Endpoint:
    category: str
    class_id: str
    ordinal: int
    name: str
    interface: str
    template_id: int
    speed: int
    zone_id: int | None = None
    physical_port: int | None = None
    connection_id: int | None = None
    nic_id: int | None = None
    port_index: int | None = None
    lane: int | None = None


@dataclass(frozen=True)
class _NativePort:
    name: str
    number: int
    zone_id: int
    speed: int

    def endpoint(self, category, key, ordinal, name, catalog):
        return Endpoint(category, key, ordinal, name, self.name, catalog[self.name].pk,
                        self.speed, self.zone_id, self.number)


@dataclass(frozen=True)
class Resolution:
    summary: dict
    errors: list
    racks: tuple = ()
    links: tuple = ()
    pooled: int = 0
    fabric: str = ''
    placements: tuple[Placement, ...] = ()

    @property
    def wiring(self):
        # Class and ordinal identify both mounts. Names are display values.
        by_key = {(p.category, p.class_id, p.ordinal): p for p in self.placements}
        for a, b in self.links:
            origin = by_key[a.category, a.class_id, a.ordinal]
            destination = by_key[b.category, b.class_id, b.ordinal]
            yield destination.fabric, a, origin.location, b, destination.location

    @property
    def totals(self):
        hosts = sum(row.demand for row in self.racks)
        switches = sum(row['effective'] for row in self.summary.values())
        return {'Devices': hosts + switches, 'Servers': hosts, 'Switches': switches, 'Cables': len(self.links)}


class Refused(Exception):
    def __init__(self, *errors):
        self.errors = list(errors)


def _error(row, code, message, **details):
    zone = row.target_zone
    leaf = zone.switch_class
    return dict(code='rack_local_' + code, switch_class=leaf.switch_class_id,
                fabric=leaf.fabric_name, zone=zone.zone_name,
                error=f'{leaf.fabric_name} ({zone}): {message}', **details)


def _require(condition, row, code, message):
    if not condition:
        raise Refused(_error(row, code, message))


def _geometry(server, row):
    key = server.server_class_id
    _require(server.place_in_racks, row, 'missing_input', f'Enable rack placement for {key}.')
    _require(not server.membership_only, row, 'unsupported', f'{key} needs positions, not membership only.')
    density = server.servers_per_rack
    _require(density and density > 0 and server.quantity > 0, row, 'missing_input',
             f'Set positive quantities and servers per rack for {key}.')
    height = server.server_device_type.u_height
    _require(height and height > 0 and height == int(height), row, 'missing_input',
             f'{key} requires a positive whole-U height.')
    _require(height * density <= 42, row, 'space', f'{key} exceeds the configured 42U rack capacity.')
    leaf = row.target_switch_class
    _require(leaf.override_quantity is None, row, 'conflict', 'Remove the local leaf quantity override.')
    _require(leaf.device_type_extension.device_type.u_height == 1, row, 'unsupported',
             'The local leaf must occupy exactly 1U.')
    return density, int(height)


def _zones(row, switch, expected):
    profile = switch.device_type_extension
    key = switch.switch_class_id
    _require(profile.hedgehog_profile_name and profile.hedgehog_profile_name.strip(),
             row, 'missing_input', f'{key} needs a switch profile.')
    _require(not profile.hedgehog_roles or switch.hedgehog_role in profile.hedgehog_roles,
             row, 'unsupported', f'{key} has a profile that excludes its switch role.')
    _require(switch.topology_mode and switch.fabric_name.strip(), row, 'missing_input',
             f'{key} needs an explicit topology and fabric.')
    _require(switch.topology_mode == 'spine-leaf' and switch.fabric_class == 'managed',
             row, 'unsupported', f'{key} uses unsupported {switch.topology_mode} / {switch.fabric_class}.')
    _require(not (switch.mclag_pair or switch.redundancy_type or switch.redundancy_group or switch.groups),
             row, 'unsupported', f'{key} cannot use MLAG or redundancy groups ({switch.redundancy_type}).')
    zones = list(switch.port_zones.select_related('breakout_option'))
    _require(len(zones) == len(expected) and {z.zone_type for z in zones} == expected,
             row, 'unsupported', f'{key} requires explicit zones {sorted(expected)} only.')
    _require(not SwitchPortZone.objects.filter(peer_zone__in=zones).exists(),
             row, 'unsupported', f'{key} cannot be a peer target.')
    seen = set()
    slots = {}
    for zone in zones:
        _require(not zone.peer_zone_id, row, 'unsupported', f'{zone} cannot use a peer target.')
        _require(zone.allocation_strategy == 'sequential', row, 'unsupported', f'{zone} must be sequential.')
        mode = zone.breakout_option
        _require(mode and mode.logical_ports == 1 and mode.from_speed == mode.logical_speed
                 and (not profile.supported_breakouts or mode.breakout_id in profile.supported_breakouts),
                 row, 'port', f'{zone} requires an explicit supported native port mode.')
        try:
            ports = tuple(_NativePort(f'E1/{n}', n, zone.pk, mode.logical_speed)
                          for n in PortSpecification(zone.port_spec).parse())
        except ValidationError as exc:
            raise Refused(_error(row, 'port', f'{zone}: {exc}')) from exc
        for port in ports:
            _require(port.number not in seen, row, 'port', f'{key} zones overlap at {port.name}.')
            seen.add(port.number)
        slots[zone.zone_type] = (ports, mode.logical_speed)
    return slots, {t.name: t for t in InterfaceTemplate.objects.filter(device_type_id=profile.device_type_id)}


def _source(row):
    nic = row.nic
    _require(nic.server_class_id == row.server_class_id and nic.nic_id.strip(), row, 'conflict',
             'Choose a named NIC on this server class.')
    templates = sorted(InterfaceTemplate.objects.filter(module_type_id=nic.module_type_id),
                       key=lambda t: [int(p) if p.isdigit() else p.lower() for p in re.split(r'(\d+)', t.name)])
    _require(0 <= row.port_index < len(templates), row, 'port',
             f'{nic.nic_id} has no interface at index {row.port_index}.')
    template = templates[row.port_index]
    name = f'{nic.nic_id}-{template.name}'
    _require(template.name.strip() and len(name) <= 64 and '{' not in name and '}' not in name,
             row, 'unsupported', 'Use an explicit NIC interface name that needs no substitution or truncation.')
    return name, template


def device_name_keys(names):
    """Match NetBox's Lower(name) using the database locale, without changing display names."""
    with connection.cursor() as cursor:
        cursor.execute('SELECT lower(name) FROM unnest(%s::text[]) AS planned(name)', [names])
        return [key for key, in cursor.fetchall()]


def _names(plan, local):
    devices, racks = set(), set()
    templates = {}

    def render(category, key, count, switch=None):
        if category not in templates:
            templates[category] = inventory_template(plan, category)
        names = []
        rack = category == 'rack'
        used = racks if rack else devices
        for index in range(0 if rack else 1, count if rack else count + 1):
            try:
                name = render_inventory_name(
                    templates[category], DeviceGenerator.DEFAULT_SITE_SLUG, category, key, index,
                    switch.fabric_name if switch else '', switch.hedgehog_role if switch else '',
                )
            except (ValueError, IndexError, AttributeError) as exc:
                raise Refused(_error(local, 'conflict', f'Invalid {category} name: {exc}')) from exc
            if rack:
                limit = Rack._meta.get_field('name').max_length
                _require(len(name) <= limit, local, 'conflict', f'The rack name exceeds {limit} characters.')
            _require(name.strip() and name not in used, local, 'conflict', f'Empty or duplicate name {name}.')
            used.add(name)
            names.append(name)
        return names

    return render


def _rack_rows(row, names, leaves, capacity, density, height):
    errors = []
    racks = []
    for i, (rack, leaf) in enumerate(zip(names, leaves, strict=True)):
        demand = min(density, row.server_class.quantity - i * density)
        positions = tuple(43 - (slot + 1) * height for slot in range(demand))
        if positions[-1] <= 1:
            errors.append(_error(row, 'space', f'{rack} has a server overlapping the leaf at U1.', rack=rack))
        if demand > capacity:
            errors.append(_error(
                row, 'capacity',
                f'{rack} needs {demand} {row.target_switch_class.fabric_name} ports on {row.target_zone}. '
                f'Only {capacity} are available. One switch per rack is required. '
                'Increase eligible ports or reduce servers per rack.',
                rack=rack, required=demand, available=capacity,
            ))
        racks.append(RackDemand(i, rack, leaf, demand, capacity, positions))
    if errors:
        raise Refused(*errors)
    return tuple(racks)


# Only these native combinations have a physical contract in this proof.
_NATIVE = {1: '1000base-t', 100: '100gbase-x-qsfp28'}


def _access(row, hosts, leaves, ports, rate, types, racks):
    source, template = _source(row)
    expected = _NATIVE.get(rate)
    _require(rate == (1 if racks else 100), row, 'port',
             'Use native 1G management and 100G data access ports.')
    errors = []
    offset = 0
    for i, leaf in enumerate(leaves):
        if racks:
            demand = racks[i].demand
        else:
            # Ordinary same-switch, contiguous groups, larger groups first.
            size, extra = divmod(len(hosts), len(leaves))
            demand = size + (i < extra)
        _require(demand <= len(ports), row, 'capacity', f'{leaf} needs {demand} ports, has {len(ports)}.')
        if demand and (not expected or template.type != expected or row.speed != rate):
            problem = f'{source} is incompatible with the requested {rate}G native access port.'
        else:
            missing = next((p.name for p in ports[:demand]
                            if p.name not in types or types[p.name].type != expected), None)
            problem = f'{leaf} needs a compatible {rate}G template at {missing}.' if missing else None
        if problem:
            details = {'rack': racks[i].rack} if racks else {}
            errors.append(_error(row, 'port', f'{racks[i].rack}: {problem}' if racks else problem, **details))
            offset += demand
            continue
        for slot in range(demand):
            yield (Endpoint('server', row.server_class.server_class_id, offset + 1, hosts[offset],
                            source, template.pk, rate, connection_id=row.pk, nic_id=row.nic_id,
                            port_index=row.port_index),
                   ports[slot].endpoint('leaf', row.target_switch_class.switch_class_id, i + 1, leaf, types))
            offset += 1
    if errors:
        raise Refused(*errors)
    # An unusable spare cannot be presented as free capacity. Report consumed
    # failures first so a short last rack never inherits another rack's error.
    for port in ports:
        _require(port.name in types and types[port.name].type == expected, row, 'port',
                 f'Incompatible spare access template at {port.name}.')


def _upstream(row, leaves, up, leaf_types, spine, render, placements):
    zones, types = _zones(row, spine, {'fabric'})
    ports, rate = zones['fabric']
    uplinks, speed = up
    key = spine.switch_class_id
    _require(speed == rate == 100, row, 'spine', f'{key} has incompatible uplink speeds.')
    _require(len(uplinks) % 2 == 0, row, 'spine', 'Uplinks must split equally across two spines.')
    per_spine = len(uplinks) // 2
    load = len(leaves) * per_spine
    _require(load <= len(ports), row, 'spine', f'{key} needs {load} ports per spine, has {len(ports)}.')
    # Capacity minimum is computed from staged effective leaves, never a previous saved result.
    spine.calculated_quantity = ceil(2 * load / len(ports))
    _require(spine.effective_quantity == 2, row, 'spine',
             f'{key} has {spine.effective_quantity} effective spines. Exactly two are required.')
    for owner, names, catalog in ((row.target_switch_class.switch_class_id, uplinks, leaf_types),
                                  (key, ports[:load], types)):
        for port in names:
            name = port.name
            _require(name in catalog and catalog[name].type == _NATIVE[speed], row, 'port',
                     f'Missing or incompatible {speed}G fabric template at {owner}/{name}.')
    spines = render('spine', key, 2, spine)
    placements.extend(Placement('spine', key, i, name, spine.fabric_name)
                      for i, name in enumerate(spines, start=1))
    for i, leaf in enumerate(leaves):
        for j, uplink in enumerate(uplinks):
            s, lane = divmod(j, per_spine)
            yield (uplink.endpoint('leaf', row.target_switch_class.switch_class_id, i + 1, leaf, leaf_types),
                   ports[i * per_spine + lane].endpoint('spine', key, s + 1, spines[s], types))


def _resolve(plan, local, switches):
    server = local.server_class
    if local.target_switch_class.pk not in switches:
        raise Refused(dict(code='rack_local_conflict', switch_class='', error='Cross-plan switch reference.'))
    density, height = _geometry(server, local)
    _require(plan.server_classes.count() == 1, local, 'unsupported', 'Use one positioned server class.')
    rows = list(server.connections.select_related('server_class', 'nic', 'target_zone__switch_class')
                .order_by('pk'))
    _require(sum(bool(r.rack_policy) for r in rows) == 1 and local.rack_policy == local.ONE_LOCAL,
             local, 'conflict', 'Use one explicit local connection.')
    _require(local.port_type == 'ipmi' and local.target_zone.zone_type == 'oob',
             local, 'unsupported', 'Select an IPMI port and OOB zone.')
    _require(not PlanServerConnection.objects.filter(target_zone__switch_class__plan=plan)
             .exclude(server_class=server).exists(), local, 'conflict', 'Foreign connection on a plan switch.')
    render = _names(plan, local)
    hosts = render('server', server.server_class_id, server.quantity)
    count = ceil(server.quantity / density)
    rack_names = render('rack', server.server_class_id, count)
    links = []
    placements = []
    used = set()
    terminals = set()
    racks = ()
    pooled = 0
    for row in sorted(rows, key=lambda r: r.pk != local.pk):
        scoped = row.pk == local.pk
        _require(row.target_switch_class.pk in switches, local, 'conflict', 'Cross-plan switch reference.')
        leaf = switches[row.target_switch_class.pk]
        _require((row.nic_id, row.port_index) not in terminals, local, 'port',
                 f'{row.connection_id} reuses {row.nic.nic_id} index {row.port_index}.')
        terminals.add((row.nic_id, row.port_index))
        _require(leaf.pk not in used, local, 'conflict', f'{row.connection_id} shares a dedicated leaf.')
        _require(row.ports_per_connection == 1 and row.hedgehog_conn_type == 'unbundled'
                 and row.distribution == 'same-switch' and row.rail is None, row, 'unsupported',
                 'Use one unbundled port, same-switch distribution and no rail.')
        kind = 'oob' if scoped else 'server'
        _require(leaf.hedgehog_role == 'server-leaf' and row.target_zone.zone_type == kind
                 and (scoped or row.port_type == 'data'), row, 'unsupported',
                 f'{row.connection_id} requires a dedicated {kind} server leaf.')
        zones, types = _zones(row, leaf, {kind, 'uplink'})
        ports, rate = zones[kind]
        _require(leaf.uplink_ports_per_switch in (None, len(zones['uplink'][0])), row, 'conflict',
                 'Uplink override conflicts with explicit uplink zone.')
        try:
            ordinary = calculate_switch_quantity(leaf)
        except ValidationError as exc:
            raise Refused(_error(row, 'port', str(exc))) from exc
        leaf.calculated_quantity = count if scoped else ordinary
        _require(leaf.effective_quantity > 0, row, 'capacity', 'No effective leaf capacity.')
        leaves = render('leaf', leaf.switch_class_id, leaf.effective_quantity, leaf)
        if scoped:
            pooled = ordinary
            racks = _rack_rows(row, rack_names, leaves, len(ports), density, height)
            for rack in racks:
                ordinal = rack.index + 1
                placements.append(Placement('leaf', leaf.switch_class_id, ordinal, rack.leaf,
                                            leaf.fabric_name, rack.index, rack.rack, 1, 'front'))
                for slot, position in enumerate(rack.host_positions):
                    index = rack.index * density + slot
                    placements.append(Placement('server', server.server_class_id, index + 1, hosts[index],
                                                '', rack.index, rack.rack, position, 'front'))
        else:
            placements.extend(Placement('leaf', leaf.switch_class_id, i, name, leaf.fabric_name)
                              for i, name in enumerate(leaves, start=1))
        links.extend(_access(row, hosts, leaves, ports, rate, types, racks if scoped else ()))
        spines = [s for s in switches.values() if s.fabric_name == leaf.fabric_name and s.hedgehog_role == 'spine']
        _require(len(spines) == 1 and spines[0].pk not in used, row, 'spine',
                 'Require a single dedicated spine class in this fabric.')
        links.extend(_upstream(row, leaves, zones['uplink'], types, spines[0], render, placements))
        used.update((leaf.pk, spines[0].pk))

    _require(used == set(switches), local, 'unsupported', 'The plan contains unassigned switch classes.')
    # All rendered devices share one site and tenant. Racks have a separate namespace.
    keys = device_name_keys([p.name for p in placements])
    _require(len(set(keys)) == len(keys), local, 'conflict',
             'Two planned devices have a duplicate name when case is ignored.')
    endpoints = {(end.name, end.interface) for link in links for end in link}
    _require(len(endpoints) == 2 * len(links), local, 'port', 'Two connections reuse a rendered terminal.')
    summary = {s.switch_class_id: dict(calculated=s.calculated_quantity, override=s.override_quantity,
                                       effective=s.effective_quantity) for s in switches.values()}
    return Resolution(summary, [], racks, tuple(links), pooled, local.target_switch_class.fabric_name,
                      tuple(placements))


@transaction.atomic
def resolve_rack_plan(plan, *, save=False):
    """Stage every class before the only write. Preview never persists a calculation."""
    rows = local_connections(plan)
    switches = plan.switch_classes.order_by('pk')
    if save:
        type(plan).objects.select_for_update().get(pk=plan.pk)
        rows = rows.select_for_update(of=('self',))
        switches = switches.select_for_update(of=('self',))
    local = rows.select_related('server_class__server_device_type', 'target_zone__switch_class').first()
    if local is None:
        return Resolution({}, [dict(code='rack_local_missing_input', switch_class='',
                                    error='The rack policy changed. Reload the plan.')])
    staged = {s.pk: s for s in switches.select_related('device_type_extension__device_type')}
    try:
        result = _resolve(plan, local, staged)
    except Refused as exc:
        return Resolution({}, exc.errors)
    if save:
        PlanSwitchClass.objects.bulk_update(list(staged.values()), ['calculated_quantity'])
    return result
