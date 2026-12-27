"""#827 stored R2 and shrink inventory, independent of preview and exports.

The forced-three and six-host controls exercise the ordinary generator.
Changing mounts in a test transaction calibrates the observer only. It
does not exercise or simulate a successful rack-local generation.
"""
from collections import defaultdict
from contextlib import contextmanager

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Q
from django.test import TestCase

from dcim.models import Cable, CableTermination, Device, Interface, Module, ModuleBay, Rack, Site

from netbox_hedgehog.services.device_generator import DeviceGenerator
from netbox_hedgehog.utils.topology_calculations import update_plan_calculations

from .rack_local_fixture import build_legacy_plan, read_input
from .test_rack_local_contract import FRONTEND, HOSTS, LEGACY, LOCAL, MGMT_UPLINKS, _pairs


def _check_ends(test, ports, cables, ends, pairs):
    """Read the through rows first. Check Interface.cable separately."""
    by_side = defaultdict(list)
    interface_type = ContentType.objects.get_for_model(Interface).pk
    seen = set()
    for end in ends:
        test.assertIn(end.cable_id, cables, 'foreign cable')
        test.assertEqual(end.termination_type_id, interface_type, 'termination type')
        test.assertIn(end.termination_id, ports, 'foreign endpoint')
        test.assertNotIn(end.termination_id, seen, 'reused endpoint')
        seen.add(end.termination_id)
        by_side[end.cable_id, end.cable_end].append(end)
    test.assertEqual(set(by_side), {(pk, side) for pk in cables for side in 'AB'}, 'termination sides')
    test.assertEqual(len(seen), 2 * len(cables), 'termination count')
    actual = []
    for pk, cable in cables.items():
        names = []
        for side in 'AB':
            end, = by_side[pk, side]
            port = ports[end.termination_id]
            test.assertEqual((port.cable_id, port.cable_end, port.device_id),
                             (pk, side, end._device_id), 'termination/cache disagreement')
            names.append(f'{port.device.name}/{port.name}')
        actual.append(names)
        metadata = cable.custom_field_data
        server = next((name for name in names if name.startswith('h-')), None)
        if server:
            expected = ('management', 'oob') if server.endswith('/mgmt-p0') else ('frontend', 'server')
            test.assertEqual((metadata.get('hedgehog_connection_id'), metadata.get('hedgehog_zone'),
                              metadata.get('hedgehog_conn_type')), (*expected, 'unbundled'), 'cable metadata')
    test.assertEqual(seen, {pk for pk, port in ports.items() if port.cable_id is not None}, 'occupied set')
    test.assertFalse(any(p.cable_end for p in ports.values() if p.pk not in seen), 'free port with cached side')
    test.assertEqual(_pairs(actual), _pairs(pairs), 'cable pairs')


def _check_cells(test, plan, devices, racks, hosts, local):
    # Rack index, switch, server span, per-zone cursor start, ports and split flag.
    expected = [
        (0, 'a-01', 0, 2, 0, [1, 2, 3], False),
        (1, 'a-01', 3, 5, 3, [4, 5, 6], False),
        (0, 'l-01', 0, 2, 0, [1, 2, 3], False),
    ]
    if hosts == 7:
        expected.append((2, 'a-01', 6, 6, 6, [7], False))
    if hosts == 6 or local:
        expected.append((1, 'l-02', 3, 5, 0, [1, 2, 3], False))
        if hosts == 7:
            expected.append((2, 'l-03', 6, 6, 0, [1], False))
    else:
        expected.extend([
            (1, 'l-02', 3, 4, 0, [1, 2], True),
            (1, 'l-03', 5, 5, 0, [1], True),
            (2, 'l-03', 6, 6, 1, [2], False),
        ])
    server = plan.server_classes.get(server_class_id='h')
    zones = {key: plan.switch_classes.get(switch_class_id=key).port_zones.get(
        zone_type=kind, zone_name=kind,
    ) for key, kind in [('l', 'oob'), ('a', 'server')]}
    wanted = []
    for index, switch, lo, hi, start, numbers, split in expected:
        names = [f'E1/{n}' for n in numbers]
        wanted.append((server.pk, racks[f'rack-{index:02}'].pk, devices[switch].pk, zones[switch[0]].pk,
                       index, 'same-switch', start, start + len(names) - 1, lo, hi, names[0], names[-1],
                       names, numbers, numbers, len(names), split))
    test.assertCountEqual(plan.locality_ranges.values_list(
        'server_class_id', 'rack_id', 'switch_id', 'zone_id', 'rack_index', 'distribution',
        'alloc_seq_start', 'alloc_seq_end', 'server_ordinal_start', 'server_ordinal_end',
        'logical_name_first', 'logical_name_last', 'logical_sequence', 'physical_sequence',
        'physical_ports_distinct', 'port_count', 'spans_boundary',
    ), wanted, 'locality')


def assert_stored_r2(test, plan, *, hosts, local):
    """Check all physical records for the 7/6-host inputs in #827 comment 8116084084."""
    test.assertIn(hosts, (6, 7))
    source = read_input()
    site = Site.objects.get(slug='hedgehog')
    scope = {'custom_field_data__hedgehog_plan_id': str(plan.pk)}

    def owned(model):
        rows = model.objects.filter(**scope)
        test.assertCountEqual(rows.values_list('pk', flat=True),
                              rows.filter(tags__slug='hedgehog-generated').values_list('pk', flat=True),
                              f'ownership {model.__name__}')
        return rows

    servers = list(HOSTS)[:hosts]
    rack_names = ['rack-00', 'rack-01', 'rack-02'][:3 if hosts == 7 else 2]
    leaves = ['l-01', 'l-02', 'l-03'][:len(rack_names)]
    switches = leaves + ['a-01', 'm-01', 'm-02', 'f-01', 'f-02']
    rack_rows = owned(Rack)
    test.assertCountEqual(rack_rows.values_list('name', 'site_id', 'u_height', 'starting_unit'),
                          [(name, site.pk, 42, 1) for name in rack_names], 'racks')
    racks = {rack.name: rack for rack in rack_rows}
    rows = owned(Device).select_related('device_type')
    test.assertCountEqual([d.name for d in rows], servers + switches, 'device inventory')
    devices = {d.name: d for d in rows}
    for name, device in sorted(devices.items()):
        test.assertEqual(device.site_id, site.pk)
        test.assertEqual(device.custom_field_data['hedgehog_class'], name[0])
        location = (None, None, None)
        if name in servers:
            rack, u, *_ = HOSTS[name]
            location = (racks[rack].pk, u, 'front')
            spec = source['host']
        else:
            spec = source['switches'][name[0]]
            test.assertEqual(device.custom_field_data['hedgehog_fabric'], spec['fabric'])
            if local and name in leaves:
                location = (racks[rack_names[leaves.index(name)]].pk, 1, 'front')
        test.assertEqual((device.device_type.model, device.device_type.u_height), (spec['model'], spec['height']))
        test.assertEqual((device.rack_id, device.position, device.face), location, f'mount {name}')

    ids = [device.pk for device in rows]
    nics = [(devices[h].pk, kind) for h in servers for kind in ('mgmt', 'data')]
    bays = ModuleBay.objects.filter(device_id__in=ids)
    test.assertCountEqual(bays.values_list('device_id', 'name', 'module_id'),
                          [(pk, name, None) for pk, name in nics], 'root bays')
    modules = Module.objects.filter(device_id__in=ids).select_related('module_bay', 'module_type')
    test.assertCountEqual([(m.device_id, m.module_bay.device_id, m.module_bay.name,
                            m.module_type.model, m.custom_field_data.get('hedgehog_plan_id')) for m in modules],
                          [(pk, pk, kind, f'{kind}-827', str(plan.pk)) for pk, kind in nics], 'NIC modules')
    module_ids = {(m.device_id, m.module_bay.name): m.pk for m in modules}
    expected = {}
    for pk, kind in nics:
        expected[pk, f'{kind}-p0'] = (module_ids[pk, kind], '1000base-t' if kind == 'mgmt' else '100gbase-x-qsfp28')
    native = {}
    for switch in switches:
        for zone, spec in source['switches'][switch[0]]['zones'].items():
            for number in spec['ports']:
                key = devices[switch].pk, f'E1/{number}'
                expected[key] = (None, source['interfaces'][str(spec['gbps'])]['type'])
                native[key] = (zone, number)
    ports = {p.pk: p for p in Interface.objects.filter(device_id__in=ids).select_related('device')}
    test.assertCountEqual([(p.device_id, p.name, p.module_id, p.type) for p in ports.values()],
                          [(*key, *value) for key, value in expected.items()], 'installed interfaces')
    for p in ports.values():
        if p.cable_id and p.module_id is None:
            data = p.custom_field_data
            test.assertEqual((data['hedgehog_zone'], data['hedgehog_physical_port'], data['hedgehog_breakout_index'],
                              data['hedgehog_plan_id']), (*native[p.device_id, p.name], None, str(plan.pk)),
                             'native terminal')

    management = LOCAL if local or hosts == 6 else LEGACY
    pairs = management[:hosts] + FRONTEND[:hosts] + FRONTEND[-2:] + MGMT_UPLINKS[:2 * len(leaves)]
    cables = owned(Cable).in_bulk()
    ends = CableTermination.objects.filter(
        Q(cable_id__in=cables) | Q(_device_id__in=ids) |
        Q(termination_type=ContentType.objects.get_for_model(Interface), termination_id__in=ports)
    )
    _check_ends(test, ports, cables, ends, pairs)
    used = {end for pair in pairs for end in pair}
    labels = {d.pk: d.name for d in rows}
    free = {f'{labels[pk]}/{port}' for pk, port in expected} - used
    test.assertCountEqual([f'{p.device.name}/{p.name}' for p in ports.values() if p.cable_id is None], free)
    test.assertEqual((len(ports), len(used), len(free)), (58, 44, 14) if hosts == 7 else (50, 36, 14))
    _check_cells(test, plan, devices, racks, hosts, local)


class StoredInventoryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.plan = build_legacy_plan('R2')
        cls.plan.switch_classes.filter(switch_class_id='l').update(override_quantity=3)
        result = update_plan_calculations(cls.plan)
        if result['errors']:
            raise AssertionError(result['errors'])
        DeviceGenerator(cls.plan).generate_all()

    def _check(self):
        assert_stored_r2(self, self.plan, hosts=7, local=False)

    @contextmanager
    def _damage(self, message):
        self._check()
        with transaction.atomic():
            yield
            with self.assertRaisesRegex(AssertionError, message):
                self._check()
            transaction.set_rollback(True)

    def _port(self, name):
        device, interface = name.split('/', 1)
        return Interface.objects.get(device__name=device, name=interface,
                                     device__custom_field_data__hedgehog_plan_id=str(self.plan.pk))

    def test_forced_three_pooled_complete_inventory(self):
        self._check()

    def test_swaps_with_consistent_caches(self):
        for left, right in [('l-01/E1/1', 'l-01/E1/2'), ('l-01/E1/3', 'l-02/E1/1'),
                            ('a-01/E1/3', 'a-01/E1/4'), ('m-01/E1/1', 'm-01/E1/2'),
                            ('m-01/E1/1', 'f-01/E1/1')]:
            with self.subTest(left=left, right=right), self._damage('cable pairs'):
                a, b = self._port(left), self._port(right)
                for port, target in [(a, b), (b, a)]:
                    end = CableTermination.objects.filter(cable_id=port.cable_id, termination_id=port.pk,
                                                          termination_type=ContentType.objects.get_for_model(Interface))
                    self.assertEqual(end.update(cable_id=target.cable_id), 1)
                    Interface.objects.filter(pk=port.pk).update(cable_id=target.cable_id)

    def test_termination_drift_without_cache_change(self):
        with self._damage('termination/cache disagreement'):
            host, spare = self._port('h-01/mgmt-p0'), self._port('a-01/E1/8')
            end = CableTermination.objects.filter(cable_id=host.cable_id, termination_id=host.pk)
            self.assertEqual(end.update(termination_id=spare.pk), 1)
            self.assertEqual(self._port('h-01/mgmt-p0').cable_id, host.cable_id)
            self.assertIsNone(self._port('a-01/E1/8').cable_id)

    def test_wrong_cached_side_and_termination_device(self):
        port = self._port('h-01/mgmt-p0')
        with self._damage('termination/cache disagreement'):
            Interface.objects.filter(pk=port.pk).update(cable_end=port.opposite_cable_end)
        with self._damage('termination/cache disagreement'):
            end = CableTermination.objects.filter(cable_id=port.cable_id, termination_id=port.pk)
            self.assertEqual(end.update(_device_id=self._port('h-02/mgmt-p0').device_id), 1)

    def test_endpoint_reuse_in_detached_rows(self):
        # Do not rely on the DB accepting an illegal duplicate termination.
        scope = {'custom_field_data__hedgehog_plan_id': str(self.plan.pk)}
        ports = Interface.objects.filter(device__in=Device.objects.filter(**scope)).select_related('device').in_bulk()
        cables = Cable.objects.filter(**scope).in_bulk()
        ends = list(CableTermination.objects.filter(cable_id__in=cables))
        pairs = LEGACY + FRONTEND + MGMT_UPLINKS
        _check_ends(self, ports, cables, ends, pairs)
        ends[1].termination_id = ends[0].termination_id
        with self.assertRaisesRegex(AssertionError, 'reused endpoint'):
            _check_ends(self, ports, cables, ends, pairs)

    def test_host_position_and_face(self):
        host = Device.objects.filter(name='h-07', custom_field_data__hedgehog_plan_id=str(self.plan.pk))
        for edit in ({'position': 41}, {'face': 'rear'}):
            with self.subTest(edit=edit), self._damage('mount h-07'):
                self.assertEqual(host.update(**edit), 1)

    def test_free_interfaces_are_checked(self):
        spare = self._port('l-01/E1/4')
        self.assertIsNone(spare.cable_id)
        for edit in ({'type': '100gbase-x-qsfp28'}, {'name': 'E1/99'}):
            with self.subTest(edit=edit), self._damage('installed interfaces'):
                Interface.objects.filter(pk=spare.pk).update(**edit)
        with self._damage('installed interfaces'):
            Interface.objects.create(device=spare.device, name='E1/99', type=spare.type)

    def test_wrong_nic_bay_and_interface_index(self):
        mgmt, data = self._port('h-01/mgmt-p0'), self._port('h-01/data-p0')
        with self._damage('root bays'):
            ModuleBay.objects.filter(pk=mgmt.module.module_bay_id).update(name='wrong-slot')
        for edit in ({'module_id': data.module_id}, {'name': 'mgmt-p1'}):
            with self.subTest(edit=edit), self._damage('installed interfaces'):
                Interface.objects.filter(pk=mgmt.pk).update(**edit)

    def test_provenance_and_locality(self):
        port = self._port('l-02/E1/2')
        with self._damage('ownership Rack'):
            Rack.objects.get(name='rack-01', custom_field_data__hedgehog_plan_id=str(self.plan.pk)).tags.clear()
        with self._damage('ownership Device'):
            port.device.tags.clear()
        with self._damage('ownership Cable'):
            port.cable.tags.clear()
        with self._damage('cable metadata'):
            cable = port.cable
            cable.custom_field_data['hedgehog_connection_id'] = 'frontend'
            cable.save()
        with self._damage('native terminal'):
            port.custom_field_data['hedgehog_breakout_index'] = 0
            port.save()
        with self._damage('locality'):
            changed = self.plan.locality_ranges.filter(rack_index=0, zone__zone_type='oob')
            self.assertEqual(changed.update(spans_boundary=True), 1)


class CoincidentWiringTests(TestCase):
    def test_six_hosts_require_independent_mount_evidence(self):
        plan = build_legacy_plan('shrink')
        result = update_plan_calculations(plan)
        self.assertEqual(result['errors'], [])
        DeviceGenerator(plan).generate_all()
        assert_stored_r2(self, plan, hosts=6, local=False)
        with self.assertRaisesRegex(AssertionError, 'mount l-01'):
            assert_stored_r2(self, plan, hosts=6, local=True)

        # Calibrate the mount check only. All real cables, caches and locality
        # stay as generated. No rack policy was set on this control plan.
        racks = Rack.objects.filter(custom_field_data__hedgehog_plan_id=str(plan.pk))
        devices = Device.objects.filter(custom_field_data__hedgehog_plan_id=str(plan.pk))
        first, second = racks.get(name='rack-00'), racks.get(name='rack-01')
        one, two = devices.filter(name='l-01'), devices.filter(name='l-02')
        one.update(rack=first, position=1, face='front')
        two.update(rack=second, position=1, face='front')
        assert_stored_r2(self, plan, hosts=6, local=True)
        two.update(rack=None, position=None, face=None)
        with self.assertRaisesRegex(AssertionError, 'mount l-02'):
            assert_stored_r2(self, plan, hosts=6, local=True)
        two.update(rack=second, position=1, face='front')
        one.update(position=2)
        with self.assertRaisesRegex(AssertionError, 'mount l-01'):
            assert_stored_r2(self, plan, hosts=6, local=True)
        two.update(rack=first)
        one.update(rack=second, position=1)
        with self.assertRaisesRegex(AssertionError, 'mount l-01'):
            assert_stored_r2(self, plan, hosts=6, local=True)
