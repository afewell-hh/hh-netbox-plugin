"""Materialize #827's test-only input. No placement or allocation logic here."""
import hashlib
import json
from pathlib import Path

from dcim.models import DeviceType, InterfaceTemplate, Manufacturer, ModuleType

from netbox_hedgehog.models.topology_planning import (
    BreakoutOption, DeviceTypeExtension, NamingTemplate, PlanServerClass,
    PlanServerConnection, PlanServerNIC, PlanSwitchClass, SwitchPortZone, TopologyPlan,
)


def read_input():
    raw = Path(__file__).with_name('rack_local_v1.json').read_bytes()
    # Reviewed input on #827. Change the digest only with a new prediction.
    if hashlib.sha256(raw).hexdigest() != '197a23052506b0321c90fde3c85068f48cd7bb78544f578b07ab2a73ac0d7e5e':
        raise ValueError('Unreviewed DIET-827 fixture revision')
    return json.loads(raw)


def _create(model_class, **fields):
    obj = model_class(**fields)
    obj.full_clean()
    obj.save()
    return obj


def build_legacy_plan(case, *, omit_management=False):
    """One isolated case per test. Legacy mode deliberately omits the new field."""
    data = read_input()
    inputs = data['cases'][case]
    rack = data['rack']
    host = data['host']
    maker = _create(Manufacturer, name=data['manufacturer'], slug=data['manufacturer'].lower())
    plan = _create(TopologyPlan, name=data['plan'])
    for category, pattern in data['naming'].items():
        _create(NamingTemplate, plan=plan, device_category=category, pattern=pattern)
    server_type = _create(DeviceType, manufacturer=maker, model=host['model'],
                          slug=host['model'], u_height=host['height'])
    servers = _create(PlanServerClass, plan=plan, server_class_id=host['class'],
                      server_device_type=server_type, quantity=inputs['hosts'],
                      place_in_racks=True, servers_per_rack=rack['hosts_per_rack'],
                      membership_only=False)

    breakouts = {}
    for rate, port in data['interfaces'].items():
        # Reuse only an exact match in a pre-seeded test database.
        breakout, _ = BreakoutOption.objects.get_or_create(
            breakout_id=port['breakout'],
            defaults={'from_speed': int(rate), 'logical_speed': int(rate), 'logical_ports': 1},
        )
        if (breakout.from_speed, breakout.logical_speed, breakout.logical_ports) != (int(rate), int(rate), 1):
            raise ValueError(f'Incompatible seeded breakout: {breakout.breakout_id}')
        breakouts[int(rate)] = breakout

    zones = {}
    profiles = {}
    for key, spec in data['switches'].items():
        model = spec['model']
        if model not in profiles:
            device_type = _create(DeviceType, manufacturer=maker, model=model,
                                  slug=model, u_height=spec['height'])
            supported = set()
            for zone in spec['zones'].values():
                port = data['interfaces'][str(zone['gbps'])]
                supported.add(port['breakout'])
                for number in zone['ports']:
                    _create(InterfaceTemplate, device_type=device_type, name=f'E1/{number}',
                            type=port['type'])
            profiles[model] = _create(
                DeviceTypeExtension, device_type=device_type, hedgehog_roles=[spec['role']],
                hedgehog_profile_name=model, native_speed=spec['native_speed'],
                supported_breakouts=sorted(supported),
            )
        switch = _create(
            PlanSwitchClass, plan=plan, switch_class_id=key, fabric_name=spec['fabric'],
            fabric_class=data['fabric_class'], hedgehog_role=spec['role'],
            topology_mode=data['topology_mode'], device_type_extension=profiles[model],
            override_quantity=spec['override'],
        )
        for kind, zone in spec['zones'].items():
            # Restrictions change eligibility only. Never renumber physical uplinks.
            ports = inputs['eligible_oob'] if kind == 'oob' else zone['ports']
            zones[f'{key}/{kind}'] = _create(
                SwitchPortZone, switch_class=switch, zone_name=kind, zone_type=kind,
                port_spec=','.join(map(str, ports)), allocation_strategy=data['allocation'],
                breakout_option=breakouts[zone['gbps']],
            )

    for key, spec in data['connections'].items():
        module = _create(ModuleType, manufacturer=maker, model=spec['model'])
        _create(InterfaceTemplate, module_type=module, name=spec['template'],
                type=data['interfaces'][str(spec['gbps'])]['type'])
        nic = _create(PlanServerNIC, server_class=servers, nic_id=spec['nic'], module_type=module)
        if omit_management and key == 'management':
            continue  # The operator starts with the NIC but no management connection.
        _create(
            PlanServerConnection, server_class=servers, nic=nic, connection_id=key,
            port_index=spec['port_index'], port_type=spec['port_type'], speed=spec['gbps'],
            target_zone=zones[spec['target']], hedgehog_conn_type=spec['type'],
            ports_per_connection=spec['ports'], distribution=spec['distribution'],
        )
    return plan
