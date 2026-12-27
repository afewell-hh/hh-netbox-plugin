"""Install the already resolved placements and native links inside a rack proof."""
from collections import defaultdict

from dcim.models import Cable, Device, Interface, InterfaceTemplate, Rack

from netbox_hedgehog.models.topology_planning import PlanLocalityRange, SwitchPortZone

from ._rack_footprint import refuse
from .device_generator import DeviceGenerator
from .rack_calculation import _NATIVE


def _key(item):
    return item.category, item.class_id, item.ordinal


def _locality(plan, server, cells):
    """Only access links contribute. Split is relative to this rack and zone."""
    switches = defaultdict(set)
    for rack, device, zone in cells:
        switches[rack, zone].add(device)
    rows = []
    for (rack, device, zone), entries in cells.items():
        names = [end.interface for _, _, end in entries]
        numbers = [end.physical_port for _, _, end in entries]
        rows.append(PlanLocalityRange(
            plan=plan, server_class=server, rack=rack, switch=device, zone=zone,
            rack_index=entries[0][0].rack_index, distribution='same-switch',
            alloc_seq_start=entries[0][1], alloc_seq_end=entries[-1][1],
            server_ordinal_start=entries[0][0].ordinal - 1, server_ordinal_end=entries[-1][0].ordinal - 1,
            logical_name_first=names[0], logical_name_last=names[-1],
            logical_sequence=names, physical_sequence=numbers, physical_ports_distinct=sorted(set(numbers)),
            port_count=len(numbers), spans_boundary=len(switches[rack, zone]) > 1,
        ))
    PlanLocalityRange.objects.bulk_create(rows)


def install(scope, plan, layout):
    from .rack_transaction import _active

    if _active.get() is not scope or not scope.writing or scope.plan_id != plan.pk:
        refuse('scope')
    scope.check()
    site = DeviceGenerator._ensure_default_site()
    tag = DeviceGenerator._ensure_default_tag()
    owner = {'hedgehog_plan_id': str(plan.pk)}
    racks = {}
    for demand in layout.racks:
        rack = Rack.objects.create(site=site, name=demand.rack, status='planned', u_height=42, starting_unit=1,
                                   custom_field_data=owner.copy())
        rack.tags.add(tag)
        racks[demand.index] = rack

    server = plan.server_classes.get()
    switches = {s.switch_class_id: s for s in plan.switch_classes.select_related('device_type_extension')}
    nics = list(server.nics.select_related('module_type').order_by('pk'))
    connections = server.connections.in_bulk()
    zones = SwitchPortZone.objects.filter(switch_class__plan=plan).in_bulk()
    roles = {p.category: None for p in layout.placements}
    for category in roles:
        roles[category] = DeviceGenerator._ensure_role(category)
    placements = {_key(p): p for p in layout.placements}
    devices, cards = {}, {}
    expected = {}
    for key, placement in placements.items():
        fields = dict(owner, hedgehog_class=placement.class_id)
        if placement.category == 'server':
            device_type_id = server.server_device_type_id
        else:
            switch = switches[placement.class_id]
            device_type_id = switch.device_type_extension.device_type_id
            fields.update(hedgehog_fabric=switch.fabric_name, hedgehog_fabric_class=switch.fabric_class,
                          hedgehog_role=switch.hedgehog_role, boot_mac=DeviceGenerator._generate_boot_mac(placement.name))
        device = Device(name=placement.name, site=site, device_type_id=device_type_id,
                        role=roles[placement.category], status='planned', custom_field_data=fields,
                        rack=racks.get(placement.rack_index), position=placement.position, face=placement.face)
        device.clean()
        device.save()
        device.tags.add(tag)
        devices[key] = device
        if placement.category == 'server':
            for nic in nics:
                card = DeviceGenerator._install_nic(plan.pk, device, nic)
                cards[device.pk, nic.pk] = card.pk
                for template in InterfaceTemplate.objects.filter(module_type_id=nic.module_type_id):
                    expected[device.pk, f'{nic.nic_id}-{template.name}'] = (card.pk, template.pk, template.type)
        else:
            for template in InterfaceTemplate.objects.filter(device_type_id=device_type_id):
                expected[device.pk, template.name] = (None, template.pk, template.type)

    # NetBox instantiates the ports. Check the entire set, including spares,
    # before attaching even the first cable. Never create a missing template.
    ports = {(p.device_id, p.name): p for p in Interface.objects.filter(device__in=devices.values())}
    if set(ports) != set(expected):
        refuse('port')
    for key, port in ports.items():
        module, _, medium = expected[key]
        if port.cable_id or port.module_id != module or port.type != medium:
            refuse('port')

    used = set()

    def terminal(end):
        device = devices[_key(end)]
        key = device.pk, end.interface
        port = ports[key]
        module, template, medium = expected[key]
        if port.pk in used or template != end.template_id or medium != _NATIVE[end.speed] or end.lane is not None:
            refuse('port')
        used.add(port.pk)
        if end.category == 'server':
            definition = connections[end.connection_id]
            if (definition.nic_id != end.nic_id or definition.port_index != end.port_index
                    or module != cards[device.pk, end.nic_id]):
                refuse('port')
        else:
            zone = zones[end.zone_id]
            if zone.switch_class_id != switches[end.class_id].pk or end.physical_port is None:
                refuse('port')
            port.custom_field_data = dict(port.custom_field_data, **owner, hedgehog_zone=zone.zone_name,
                                          hedgehog_physical_port=end.physical_port, hedgehog_breakout_index=None)
            port.save()
            port.tags.add(tag)
        return port

    cells = defaultdict(list)
    cursor = defaultdict(int)
    cables = []
    for left, right in layout.links:
        a, b = terminal(left), terminal(right)
        metadata = owner.copy()
        if left.category == 'server':
            definition = connections[left.connection_id]
            zone = zones[right.zone_id]
            if definition.target_zone_id != zone.pk:
                refuse('port')
            metadata.update(hedgehog_connection_id=definition.connection_id, hedgehog_zone=zone.zone_type,
                            hedgehog_conn_type=definition.hedgehog_conn_type)
            host = placements[_key(left)]
            leaf = devices[_key(right)]
            rack = racks[host.rack_index]
            if definition.rack_policy and leaf.rack_id != rack.pk:
                refuse('space')
            cells[rack, leaf, zone].append((host, cursor[leaf, zone], right))
            cursor[leaf, zone] += 1
        cable = Cable(a_terminations=[a], b_terminations=[b], custom_field_data=metadata)
        cable.save()
        cable.tags.add(tag)
        cables.append(cable)
    _locality(plan, server, cells)
    return {Rack: list(racks.values()), Device: list(devices.values()), Cable: cables}
