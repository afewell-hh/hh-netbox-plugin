"""DIET-827 · independent reads for the physical proof (#8117651503).

These controls deliberately use the supported ordinary generator. No private
service import or prediction from the production allocator is needed here.
"""
from collections import defaultdict
from contextlib import contextmanager

from django.contrib.contenttypes.models import ContentType
from django.db import connection, transaction
from django.db.models import Q
from django.test import TestCase

from dcim.models import (
    Cable, CableTermination, Device, DeviceType, Interface, InterfaceTemplate,
    Manufacturer, Module, ModuleBay, Rack, Site,
)

from netbox_hedgehog.models.topology_planning import GenerationState, PlanLocalityRange
from netbox_hedgehog.services.device_generator import DeviceGenerator
from netbox_hedgehog.utils.topology_calculations import update_plan_calculations

from .rack_local_fixture import build_legacy_plan, read_input
from .test_rack_local_contract import FRONTEND, HOSTS, LOCAL, MGMT_UPLINKS, _pairs
from .test_rack_local_inventory import _check_cells
from .test_rack_local_physical import (
    BOTTOM_U, ORDER, POOLED_SEVEN, _inputs, _ordering_draft, _ten_edges,
)


INVENTORY = (Rack, Device, ModuleBay, Module, Interface, Cable, CableTermination, PlanLocalityRange)


def inventory_ids():
    # Include even records which have lost both ownership markers.
    return {model: set(model.objects.values_list('pk', flat=True)) for model in INVENTORY}


def assert_test_target(test):
    with connection.cursor() as cursor:
        cursor.execute('SELECT current_database()')
        actual, = cursor.fetchone()
    test.assertEqual(actual, connection.settings_dict['NAME'])
    test.assertTrue(actual.startswith('test_'), 'physical proof requires a disposable test database')
    test.assertTrue(connection.in_atomic_block)


def _ends(test, ports, cables, connections, expected):
    kind = ContentType.objects.get_for_model(Interface).pk
    ends = CableTermination.objects.filter(
        Q(cable_id__in=cables) | Q(termination_type_id=kind, termination_id__in=ports)
        | Q(_device_id__in={p.device_id for p in ports.values()})
    )
    sides = defaultdict(dict)
    attached = set()
    for end in ends:
        test.assertIn(end.cable_id, cables, 'foreign cable')
        test.assertEqual(end.termination_type_id, kind, 'non-interface termination')
        test.assertIn(end.termination_id, ports, 'foreign port')
        test.assertNotIn(end.termination_id, attached, 'reused port')
        attached.add(end.termination_id)
        port = ports[end.termination_id]
        test.assertEqual((port.cable_id, port.cable_end, port.device_id),
                         (end.cable_id, end.cable_end, end._device_id), 'termination/cache disagreement')
        test.assertNotIn(end.cable_end, sides[end.cable_id], 'duplicate cable side')
        sides[end.cable_id][end.cable_end] = f'{port.device.name}/{port.name}'

    actual = []
    for pk, cable in cables.items():
        test.assertEqual(set(sides[pk]), {'A', 'B'}, 'missing cable side')
        pair = tuple(sides[pk].values())
        actual.append(pair)
        metadata = cable.custom_field_data
        # The expected connection is keyed by the full host end, including p1.
        expected_fields = next((connections[name] for name in pair if name in connections), None)
        test.assertEqual(tuple(metadata.get(k) for k in (
            'hedgehog_connection_id', 'hedgehog_zone', 'hedgehog_conn_type',
        )), expected_fields or (None, None, None), 'cable metadata')
    test.assertEqual(_pairs(actual), _pairs(expected), 'physical pairs')
    test.assertEqual(attached, {pk for pk, p in ports.items() if p.cable_id is not None}, 'occupied set')
    test.assertFalse(any(p.cable_end for pk, p in ports.items() if pk not in attached), 'free cable side')
    return set(_pairs(actual)), set(ends.values_list('pk', flat=True))


def _locality(test, plan, devices, racks, hosts, local):
    if hosts != 10 and (local or hosts == 6):
        return _check_cells(test, plan, devices, racks, hosts, local)

    # (rack, switch, server ordinals, allocation cursor, physical ports, split)
    if hosts == 10:
        cells = []
        for rack, n, _, _ in ORDER:
            cells.extend([(rack, f'l-{n}', rack, rack, 0, [1], False),
                          (rack, 'a-1', rack, rack, rack, [n], False)])
    else:
        cells = [
            (0, 'a-01', 0, 2, 0, [1, 2, 3], False),
            (1, 'a-01', 3, 5, 3, [4, 5, 6], False),
            (2, 'a-01', 6, 6, 6, [7], False),
            (0, 'l-01', 0, 2, 0, [1, 2, 3], False),
            (1, 'l-01', 3, 3, 3, [4], True),
            (1, 'l-02', 4, 5, 0, [1, 2], True),
            (2, 'l-02', 6, 6, 2, [3], False),
        ]
    zones = {key: plan.switch_classes.get(switch_class_id=key).port_zones.get(zone_type=kind).pk
             for key, kind in [('l', 'oob'), ('a', 'server')]}
    server = plan.server_classes.get()
    wanted = []
    for index, switch, lo, hi, start, numbers, split in cells:
        rack = f'rack-{index}' if hosts == 10 else f'rack-{index:02}'
        names = [f'E1/{n}' for n in numbers]
        wanted.append((server.pk, racks[rack].pk, devices[switch].pk, zones[switch[0]], index,
                       'same-switch', start, start + len(numbers) - 1, lo, hi, names[0], names[-1],
                       names, numbers, numbers, len(numbers), split))
    test.assertCountEqual(plan.locality_ranges.values_list(
        'server_class_id', 'rack_id', 'switch_id', 'zone_id', 'rack_index', 'distribution',
        'alloc_seq_start', 'alloc_seq_end', 'server_ordinal_start', 'server_ordinal_end',
        'logical_name_first', 'logical_name_last', 'logical_sequence', 'physical_sequence',
        'physical_ports_distinct', 'port_count', 'spans_boundary',
    ), wanted, 'locality')


def assert_physical(test, plan, *, local, hosts=7, height=1, index=None, outside=None):
    """Return measured pairs. outside is the global PK set before any generation."""
    fixture = read_input()
    delta = _inputs()
    scope = {'custom_field_data__hedgehog_plan_id': str(plan.pk)}
    site = Site.objects.get(slug='hedgehog')
    observed = {}

    def owned(model):
        rows = model.objects.filter(**scope)
        ids = set(rows.values_list('pk', flat=True))
        test.assertCountEqual(ids, rows.filter(tags__slug='hedgehog-generated').values_list('pk', flat=True),
                              f'ownership {model.__name__}')
        observed[model] = ids
        return rows

    if hosts == 10:
        positions = {f'h-{n}': (f'rack-{rack}', 42) for rack, n, _, _ in ORDER}
        leaves = {f'l-{n}': f'rack-{rack}' for rack, n, _, _ in ORDER}
        remote = ['a-1', 'm-1', 'm-2', 'f-1', 'f-2']
        expected = _ten_edges(local)
        ordering = delta['ordering']
        zones = fixture['switches']
        zones['a']['zones']['server']['ports'] = ordering['frontend_server_ports']
        zones['a']['zones']['uplink']['ports'] = ordering['frontend_uplink_ports']
        for key in 'mf':
            zones[key]['zones']['fabric']['ports'] = ordering['spine_fabric_ports']
        totals = (25, 132, 84, 48, 64, 42)
    else:
        test.assertIn(hosts, (6, 7))
        positions = {host: (HOSTS[host][0], u) for host, u in
                     zip(list(HOSTS)[:hosts], BOTTOM_U[height][:hosts], strict=True)}
        leaves = {'l-01': 'rack-00', 'l-02': 'rack-01'}
        if hosts == 7 and local:
            leaves['l-03'] = 'rack-02'
        remote = ['a-01', 'm-01', 'm-02', 'f-01', 'f-02']
        access = LOCAL if local or hosts == 6 else POOLED_SEVEN
        expected = [(src.replace('mgmt-p0', f'mgmt-p{index or 0}'), dst) for src, dst in access[:hosts]]
        expected += FRONTEND[:hosts] + FRONTEND[-2:] + MGMT_UPLINKS[:2 * len(leaves)]
        if hosts == 6:
            totals = (13, 50, 36, 14, 24, 18)
        elif local:
            totals = (15, 58, 44, 14, 30, 22)
        else:
            totals = (14, 52, 40, 12, 26, 20)
        if index is not None:
            totals = (15, 65, 44, 21, 30, 22) if local else (14, 59, 40, 19, 26, 20)

    rack_rows = owned(Rack)
    test.assertCountEqual(rack_rows.values_list('name', 'site_id', 'u_height', 'starting_unit', 'status'),
                          [(name, site.pk, 42, 1, 'planned') for name in {r for r, u in positions.values()}])
    racks = {r.name: r for r in rack_rows}
    device_rows = owned(Device).select_related('device_type', 'role')
    test.assertCountEqual(device_rows.values_list('name', flat=True), [*positions, *leaves, *remote])
    devices = {d.name: d for d in device_rows}
    server = plan.server_classes.get()
    types = {s.switch_class_id: s.device_type_extension.device_type_id for s in plan.switch_classes.all()}
    types['h'] = server.server_device_type_id
    expected_ports = {}
    native = {}
    for name, device in devices.items():
        key = name[0]
        test.assertEqual(device.device_type_id, types[key], f'device type FK {name}')
        test.assertEqual(device.custom_field_data['hedgehog_class'], key)
        test.assertEqual((device.site_id, device.status), (site.pk, 'planned'))
        mount = (None, None, None)
        if name in positions:
            rack, u = positions[name]
            mount = (racks[rack].pk, u, 'front')
            test.assertEqual((device.role.slug, device.device_type.u_height), ('server', height), 'host height and role')
        else:
            spec = fixture['switches'][key]
            test.assertEqual((device.role.slug, device.device_type.u_height, device.device_type.model),
                             ('spine' if key in 'mf' else 'leaf', 1, spec['model']))
            test.assertEqual(device.custom_field_data['hedgehog_fabric'], spec['fabric'])
            test.assertEqual(device.custom_field_data['hedgehog_role'], spec['role'])
            test.assertRegex(device.custom_field_data['boot_mac'], r'^02(:[0-9a-f]{2}){5}$')
            if local and name in leaves:
                mount = (racks[leaves[name]].pk, 1, 'front')
            for kind, zone in spec['zones'].items():
                for number in zone['ports']:
                    port = (device.pk, f'E1/{number}')
                    expected_ports[port] = (None, fixture['interfaces'][str(zone['gbps'])]['type'])
                    native[port] = (kind, number)
        test.assertEqual((device.rack_id, device.position, device.face), mount, f'mount {name}')

    bays = ModuleBay.objects.filter(device_id__in=observed[Device])
    modules = Module.objects.filter(device_id__in=observed[Device])
    observed[ModuleBay] = set(bays.values_list('pk', flat=True))
    observed[Module] = set(modules.values_list('pk', flat=True))
    roots = {(devices[h].pk, slot) for h in positions for slot in ('mgmt', 'data')}
    test.assertCountEqual(bays.values_list('device_id', 'name', 'module_id', 'parent_id'),
                          [(*key, None, None) for key in roots], 'root bays')
    nic_types = dict(server.nics.values_list('nic_id', 'module_type_id'))
    test.assertCountEqual(modules.values_list('device_id', 'module_bay__device_id', 'module_bay__name',
                                              'module_type_id', 'custom_field_data__hedgehog_plan_id'),
                          [(pk, pk, slot, nic_types[slot], str(plan.pk)) for pk, slot in roots], 'module FK')
    for module in modules.select_related('module_bay'):
        slot = module.module_bay.name
        copper = slot == 'mgmt'
        for p in ([0, 1] if copper and index is not None else [0]):
            expected_ports[module.device_id, f'{slot}-p{p}'] = (
                module.pk, '1000base-t' if copper else '100gbase-x-qsfp28',
            )
    ports = {p.pk: p for p in Interface.objects.filter(device_id__in=observed[Device]).select_related('device')}
    observed[Interface] = set(ports)
    test.assertCountEqual([(p.device_id, p.name, p.module_id, p.type) for p in ports.values()],
                          [(*key, *value) for key, value in expected_ports.items()], 'installed interfaces')
    for port in ports.values():
        data = port.custom_field_data
        test.assertIsNone(data.get('hedgehog_breakout_index'), 'unexpected lane')
        if port.cable_id and not port.module_id:
            test.assertEqual((data['hedgehog_zone'], data['hedgehog_physical_port'],
                              data['hedgehog_breakout_index'], data['hedgehog_plan_id']),
                             (*native[port.device_id, port.name], None, str(plan.pk)), 'native terminal')
        elif not port.cable_id:
            test.assertEqual((data.get('hedgehog_zone'), data.get('hedgehog_physical_port')),
                             (None, None), 'stale free port')

    connections = {f'{h}/mgmt-p{index or 0}': ('management', 'oob', 'unbundled') for h in positions}
    connections.update({f'{h}/data-p0': ('frontend', 'server', 'unbundled') for h in positions})
    actual, observed[CableTermination] = _ends(test, ports, owned(Cable).in_bulk(), connections, expected)
    used = {end for pair in expected for end in pair}
    free = {f'{p.device.name}/{p.name}' for p in ports.values() if not p.cable_id}
    names = {d.pk: d.name for d in devices.values()}
    test.assertEqual(free, {f'{names[pk]}/{name}' for pk, name in expected_ports} - used)
    test.assertEqual((len(devices), len(ports), len(observed[CableTermination]), len(free),
                      sum(1 for p in ports.values() if p.cable_id and not p.module_id), len(actual)), totals)
    _locality(test, plan, devices, racks, hosts, local)
    observed[PlanLocalityRange] = set(plan.locality_ranges.values_list('pk', flat=True))
    if outside is not None:
        current = inventory_ids()
        for model in INVENTORY:
            test.assertEqual(current[model], outside[model] | observed[model], f'global {model.__name__} IDs')
            test.assertTrue(outside[model].isdisjoint(observed[model]))
    return actual


def ordinary(test, plan):
    test.assertEqual(update_plan_calculations(plan)['errors'], [])
    test.assertEqual(plan.switch_classes.get(switch_class_id='l').effective_quantity, 2)
    DeviceGenerator(plan).generate_all()
    state = GenerationState.objects.get(plan=plan)
    test.assertEqual((state.status, state.device_count, state.interface_count, state.cable_count),
                     ('generated', 14, 26, 20))


class OrdinaryFootprintTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        assert_test_target(cls())
        cls.plan = build_legacy_plan('R2')
        cls.outside = inventory_ids()
        ordinary(cls(), cls.plan)

    def check(self):
        return assert_physical(self, self.plan, local=False, outside=self.outside)

    def test_two_real_unmounted_leaves(self):
        assert_test_target(self)
        pairs = self.check()
        self.assertIn(('h-04/mgmt-p0', 'l-01/E1/4'), pairs)

    @contextmanager
    def damage(self, reason):
        self.check()
        with transaction.atomic():
            yield
            with self.assertRaisesRegex(AssertionError, reason):
                self.check()
            transaction.set_rollback(True)

    def test_stale_free_port_metadata(self):
        with self.damage('stale free port'):
            port = Interface.objects.get(device__name='a-01', name='E1/8')
            self.assertIsNone(port.cable_id)
            Interface.objects.filter(pk=port.pk).update(custom_field_data={'hedgehog_zone': 'server'})

    def test_same_model_different_fk(self):
        with self.damage('device type FK'):
            maker = Manufacturer.objects.create(name='other-827', slug='other-827')
            substitute = DeviceType.objects.create(manufacturer=maker, model='access-827',
                                                   slug='other-access-827', u_height=1)
            self.assertEqual(Device.objects.filter(name='l-01').update(device_type=substitute), 1)

    def test_extra_unmarked_device(self):
        with self.damage('global Device IDs'):
            host = Device.objects.get(name='h-01')
            Device.objects.create(site=host.site, role=host.role, device_type=host.device_type,
                                  name='unmarked', status='planned')

    def test_same_totals_changed_ends(self):
        with self.damage('physical pairs'):
            a, b = (Interface.objects.get(device__name='m-01', name=f'E1/{i}') for i in (1, 2))
            for port, other in [(a, b), (b, a)]:
                end = CableTermination.objects.filter(cable_id=port.cable_id, termination_id=port.pk,
                                                      termination_type=ContentType.objects.get_for_model(Interface))
                self.assertEqual(end.update(cable_id=other.cable_id), 1)
                Interface.objects.filter(pk=port.pk).update(cable_id=other.cable_id)


class OrdinaryVariantsTests(TestCase):
    def test_thirteen_u_and_wrong_height(self):
        assert_test_target(self)
        plan = build_legacy_plan('R2')
        server = plan.server_classes.get()
        DeviceType.objects.filter(pk=server.server_device_type_id).update(u_height=13)
        ordinary(self, plan)
        assert_physical(self, plan, local=False, height=13)
        with self.assertRaisesRegex(AssertionError, 'host height and role'):
            assert_physical(self, plan, local=False, height=1)

    def test_two_ports_selected_by_index(self):
        assert_test_target(self)
        plan = build_legacy_plan('R2')
        row = plan.server_classes.get().connections.get(connection_id='management')
        InterfaceTemplate.objects.create(module_type=row.nic.module_type, name='p1', type='1000base-t')
        type(row).objects.filter(pk=row.pk).update(port_index=1)
        ordinary(self, plan)
        assert_physical(self, plan, local=False, index=1)

    def test_ten_unpadded_pooled_is_lexical(self):
        assert_test_target(self)
        plan = build_legacy_plan('R2')
        _ordering_draft(plan, _inputs()['ordering'])
        self.assertEqual(update_plan_calculations(plan)['errors'], [])
        DeviceGenerator(plan).generate_all()
        assert_physical(self, plan, local=False, hosts=10)
        with self.assertRaisesRegex(AssertionError, 'mount l-1'):
            assert_physical(self, plan, local=True, hosts=10)
