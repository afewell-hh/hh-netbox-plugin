"""DIET-827. Predictions from issue comment 8109449419, independent of the generator."""
import csv
import json
from collections import Counter, defaultdict
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import transaction
from django.test import TestCase
from django.urls import reverse

from dcim.models import Interface, Rack

from netbox_hedgehog.models.topology_planning import (
    PlanServerClass, PlanServerNIC, PlanSwitchClass, SwitchPortZone, TopologyPlan,
)

from netbox_hedgehog.services.bom_export import get_plan_bom
from netbox_hedgehog.services.device_generator import DeviceGenerator
from netbox_hedgehog.services.yaml_generator import generate_yaml_for_plan
from netbox_hedgehog.utils.topology_calculations import update_plan_calculations

from .rack_local_fixture import build_legacy_plan


# Rows are (rack, U, local management destination, shared frontend destination).
# Do not compute these from the allocator, placement formula or locality report.
HOSTS = {
    'h-01': ('rack-00', 42, 'l-01/E1/1', 'a-01/E1/1'),
    'h-02': ('rack-00', 41, 'l-01/E1/2', 'a-01/E1/2'),
    'h-03': ('rack-00', 40, 'l-01/E1/3', 'a-01/E1/3'),
    'h-04': ('rack-01', 42, 'l-02/E1/1', 'a-01/E1/4'),
    'h-05': ('rack-01', 41, 'l-02/E1/2', 'a-01/E1/5'),
    'h-06': ('rack-01', 40, 'l-02/E1/3', 'a-01/E1/6'),
    'h-07': ('rack-02', 42, 'l-03/E1/1', 'a-01/E1/7'),
}
MGMT_UPLINKS = [
    ('l-01/E1/5', 'm-01/E1/1'), ('l-01/E1/6', 'm-02/E1/1'),
    ('l-02/E1/5', 'm-01/E1/2'), ('l-02/E1/6', 'm-02/E1/2'),
    ('l-03/E1/5', 'm-01/E1/3'), ('l-03/E1/6', 'm-02/E1/3'),
]
FRONTEND = [(h + '/data-p0', row[3]) for h, row in HOSTS.items()] + [
    ('a-01/E1/9', 'f-01/E1/1'), ('a-01/E1/10', 'f-02/E1/1'),
]
LOCAL = [(h + '/mgmt-p0', row[2]) for h, row in HOSTS.items()]
LEGACY = LOCAL[:5] + [('h-06/mgmt-p0', 'l-03/E1/1'), ('h-07/mgmt-p0', 'l-03/E1/2')]
LEGACY_PLACEMENTS = (
    [(h, rack, u, 'front') for h, (rack, u, *_) in HOSTS.items()] +
    [(name, None, None, None) for name in
     ('l-01', 'l-02', 'l-03', 'a-01', 'm-01', 'm-02', 'f-01', 'f-02')]
)


def _pairs(edges):
    """Disregard cable direction, retain multiplicity and both endpoints."""
    return sorted(tuple(sorted((a, b))) for a, b in edges)


def _pair_delta(actual, expected):
    observed = Counter(_pairs(actual))
    wanted = Counter(_pairs(expected))
    return wanted - observed, observed - wanted


def _inventory_edges(document):
    for cable in document['cables']:
        a, = cable['a_terminations']
        b, = cable['b_terminations']
        yield (a['device_name'] + '/' + a['name'], b['device_name'] + '/' + b['name'])


def _yaml_edges(content):
    for doc in yaml.safe_load_all(content):
        if doc['kind'] != 'Connection':
            continue
        spec = doc['spec']
        if set(spec) == {'fabric'}:
            for link in spec['fabric']['links']:
                yield link['leaf']['port'], link['spine']['port']
        elif set(spec) == {'unbundled'}:
            link = spec['unbundled']['link']
            yield link['server']['port'], link['switch']['port']
        else:
            raise AssertionError(f'Unexpected connection shape: {spec}')


def _export(plan):
    with TemporaryDirectory() as tmp:
        inventory = Path(tmp) / 'inventory.json'
        wiring = Path(tmp) / 'wiring.csv'
        call_command('export_plan_inventory_json', plan.pk, output=str(inventory), stdout=StringIO())
        call_command('export_interface_connections_csv', plan.pk, output=str(wiring), stdout=StringIO())
        with wiring.open(newline='', encoding='utf-8') as stream:
            csv_edges = [(r['a_device'] + '/' + r['a_interface'], r['b_device'] + '/' + r['b_interface'])
                         for r in csv.DictReader(stream)]
        return json.loads(inventory.read_text()), csv_edges


class PhysicalChecks:
    """Compare installed inventory independently of the chosen policy."""

    def assert_edges(self, actual, expected):
        self.assertEqual(_pair_delta(actual, expected), (Counter(), Counter()))

    def assert_placements(self, document, expected):
        self.assertCountEqual(
            [(d['name'], d['rack'], d['position'], d['face']) for d in document['devices']],
            expected,
        )

    def assert_terminations(self, plan, expected):
        """Join real cable IDs to installed interfaces. Check mounts separately."""
        by_cable = defaultdict(list)
        interfaces = Interface.objects.filter(
            device__custom_field_data__hedgehog_plan_id=str(plan.pk), cable__isnull=False,
        ).select_related('device', 'module__module_bay', 'module__module_type')
        for iface in interfaces:
            by_cable[iface.cable_id].append(iface.device.name + '/' + iface.name)
            if iface.device.name.startswith('h-'):
                bay, model, kind = {
                    'mgmt-p0': ('mgmt', 'mgmt-827', '1000base-t'),
                    'data-p0': ('data', 'data-827', '100gbase-x-qsfp28'),
                }[iface.name]
                self.assertEqual(iface.type, kind)
                self.assertEqual(iface.module.module_type.model, model)
                self.assertEqual(iface.module.device_id, iface.device_id)
                self.assertEqual(iface.module.module_bay.device_id, iface.device_id)
                self.assertEqual(iface.module.module_bay.name, bay, f'wrong bay for {iface.device.name}/{iface.name}')
            else:
                number = int(iface.name.removeprefix('E1/'))
                port = f'{iface.device.name}/{iface.name}'
                self.assertEqual(iface.custom_field_data['hedgehog_physical_port'], number, f'wrong parent {port}')
                self.assertIsNone(iface.custom_field_data['hedgehog_breakout_index'], f'wrong lane {port}')
                copper = iface.device.name.startswith('l-') and number <= 4
                self.assertEqual(iface.type, '1000base-t' if copper else '100gbase-x-qsfp28', f'wrong type {port}')
        self.assert_edges(by_cable.values(), expected)


class RackLocalFixtureControls(PhysicalChecks, TestCase):
    """Exercise real existing paths with the policy explicitly OFF."""

    def _forced_r2(self):
        plan = build_legacy_plan('R2')
        result = update_plan_calculations(plan)
        self.assertEqual(result['errors'], [])
        self.assertEqual(result['summary']['l']['calculated'], 2)
        leaf = plan.switch_classes.get(switch_class_id='l')
        leaf.override_quantity = 3
        leaf.save()
        self.assertEqual(update_plan_calculations(plan)['errors'], [])
        DeviceGenerator(plan).generate_all()
        return plan, leaf, *_export(plan)

    def test_r2_legacy_forced_count(self):
        plan, leaf, document, csv_edges = self._forced_r2()
        expected = _pairs(LEGACY + MGMT_UPLINKS + FRONTEND)
        self.assertEqual(len({end for pair in expected for end in pair}), 44)
        self.assert_edges(_inventory_edges(document), expected)
        self.assert_edges(csv_edges, expected)
        self.assert_terminations(plan, expected)
        self.assertCountEqual(
            [(row.hedgehog_class, row.quantity) for row in get_plan_bom(plan).base_device_items],
            [('h', 7), ('l', 3), ('a', 1), ('m', 2), ('f', 2)],
        )
        self.assert_placements(document, LEGACY_PLACEMENTS)
        self.assertCountEqual(
            Rack.objects.filter(custom_field_data__hedgehog_plan_id=str(plan.pk))
            .values_list('name', 'u_height', 'starting_unit'),
            [('rack-00', 42, 1), ('rack-01', 42, 1), ('rack-02', 42, 1)],
        )
        self.assertEqual(_pairs(_yaml_edges(generate_yaml_for_plan(plan, fabric='frontend'))),
                         _pairs(FRONTEND))
        # Legacy OOB omits IPMI links. This scoped control records the gap
        # against actual generated cables, never endorsing it for one-local.
        self.assert_edges(_yaml_edges(generate_yaml_for_plan(plan, fabric='management')), MGMT_UPLINKS)
        uplink = leaf.port_zones.get(zone_type='uplink').breakout_option
        self.assertEqual((uplink.from_speed, uplink.logical_speed, uplink.logical_ports), (100, 100, 1))
        # The physical inventory must have the original types, including free ports.
        self.assertCountEqual(
            Interface.objects.filter(device__custom_field_data__hedgehog_plan_id=str(plan.pk))
            .values_list('device__name', 'name', 'type', 'module__module_bay__name'),
            [(h, 'mgmt-p0', '1000base-t', 'mgmt') for h in HOSTS] +
            [(h, 'data-p0', '100gbase-x-qsfp28', 'data') for h in HOSTS] +
            [(leaf_name, f'E1/{n}', '1000base-t' if n <= 4 else '100gbase-x-qsfp28', None)
             for leaf_name in ('l-01', 'l-02', 'l-03') for n in range(1, 7)] +
            [('a-01', f'E1/{n}', '100gbase-x-qsfp28', None) for n in range(1, 11)] +
            [(spine, f'E1/{n}', '100gbase-x-qsfp28', None)
             for spine in ('m-01', 'm-02', 'f-01', 'f-02') for n in range(1, 5)],
        )

    def test_comparators_reject_corrupted_results(self):
        plan, _, document, _ = self._forced_r2()
        expected = LEGACY + MGMT_UPLINKS + FRONTEND
        observed = _pairs(_inventory_edges(document))
        self.assert_edges([(b, a) for a, b in observed], expected)
        self.assert_placements(document, LEGACY_PLACEMENTS)
        self.assert_terminations(plan, expected)

        left = ('h-03/mgmt-p0', 'l-01/E1/3')
        right = ('h-04/mgmt-p0', 'l-02/E1/1')
        swapped = observed.copy()
        i, j = swapped.index(left), swapped.index(right)
        swapped[i], swapped[j] = (left[0], right[1]), (right[0], left[1])
        self.assertEqual(_pair_delta(swapped, expected), (
            Counter([left, right]),
            Counter([('h-03/mgmt-p0', 'l-02/E1/1'), ('h-04/mgmt-p0', 'l-01/E1/3')]),
        ))
        with self.assertRaises(AssertionError):
            self.assert_edges(swapped, expected)
        with self.assertRaises(AssertionError):
            self.assert_edges(observed + [left], expected)

        host, = [d for d in document['devices'] if d['name'] == 'h-06']
        host['rack'] = 'rack-02'
        with self.assertRaisesRegex(AssertionError, 'h-06'):
            self.assert_placements(document, LEGACY_PLACEMENTS)

        iface = Interface.objects.get(
            device__custom_field_data__hedgehog_plan_id=str(plan.pk), device__name='h-06', name='mgmt-p0',
        )
        bay = iface.module.module_bay
        with transaction.atomic():
            type(bay).objects.filter(pk=bay.pk).update(name='unexpected-bay')
            with self.assertRaisesRegex(AssertionError, 'wrong bay for h-06/mgmt-p0'):
                self.assert_terminations(plan, expected)
            transaction.set_rollback(True)
        self.assert_terminations(plan, expected)

        access = Interface.objects.get(
            device__custom_field_data__hedgehog_plan_id=str(plan.pk), device__name='l-02', name='E1/2',
        )
        for fault, change in [
            ('parent', {'custom_field_data': {**access.custom_field_data, 'hedgehog_physical_port': 3}}),
            ('lane', {'custom_field_data': {**access.custom_field_data, 'hedgehog_breakout_index': 1}}),
            ('type', {'type': '100gbase-x-qsfp28'}),
        ]:
            with self.subTest(fault=fault), transaction.atomic():
                Interface.objects.filter(pk=access.pk).update(**change)
                with self.assertRaisesRegex(AssertionError, f'wrong {fault} l-02/E1/2'):
                    self.assert_terminations(plan, expected)
                transaction.set_rollback(True)
        self.assert_terminations(plan, expected)

    def _assert_legacy_count(self, case, hosts, ports, count):
        plan = build_legacy_plan(case)
        self.assertEqual(plan.server_classes.get().quantity, hosts)
        leaf = plan.switch_classes.get(switch_class_id='l')
        self.assertEqual(leaf.port_zones.get(zone_type='oob').port_spec, ports)
        result = update_plan_calculations(plan)
        self.assertEqual(result['errors'], [])
        self.assertEqual(result['summary']['l']['calculated'], count)
        self.assertEqual(result['summary']['l']['effective'], count)

    def test_n1_legacy_counts(self):
        self._assert_legacy_count('N1', 7, '1,2', 4)

    def test_relieved_legacy_counts(self):
        self._assert_legacy_count('relieved', 4, '1,2,3,4', 1)

    def test_shrink_legacy_counts(self):
        self._assert_legacy_count('shrink', 6, '1,2,3,4', 2)

    def test_n2_legacy_total_fits_by_crossing_a_rack_boundary(self):
        plan = build_legacy_plan('N2')
        result = update_plan_calculations(plan)
        self.assertEqual(result['errors'], [])
        self.assertEqual(result['summary']['l']['effective'], 2)
        DeviceGenerator(plan).generate_all()
        document, csv_edges = _export(plan)
        expected = _pairs([
            ('h-01/mgmt-p0', 'l-01/E1/1'), ('h-02/mgmt-p0', 'l-01/E1/2'),
            ('h-03/mgmt-p0', 'l-02/E1/1'), ('h-04/mgmt-p0', 'l-02/E1/2'),
        ] + FRONTEND[:4] + FRONTEND[-2:] + MGMT_UPLINKS[:4])
        self.assert_edges(_inventory_edges(document), expected)
        self.assert_edges(csv_edges, expected)
        self.assert_terminations(plan, expected)
        self.assert_placements(
            document, [(h, rack, u, 'front') for h, (rack, u, *_) in list(HOSTS.items())[:4]] +
            [(name, None, None, None) for name in
             ('l-01', 'l-02', 'a-01', 'm-01', 'm-02', 'f-01', 'f-02')],
        )
        zone = plan.switch_classes.get(switch_class_id='l').port_zones.get(zone_type='oob')
        self.assertEqual(zone.port_spec, '1,2')
        self.assertCountEqual(
            Interface.objects.filter(
                device__custom_field_data__hedgehog_plan_id=str(plan.pk),
                device__name__in=['l-01', 'l-02'], cable__isnull=True,
            ).values_list('device__name', 'name', 'type'),
            [(leaf, port, '1000base-t') for leaf in ('l-01', 'l-02') for port in ('E1/3', 'E1/4')],
        )

    def test_management_add_starts_in_server_context(self):
        plan = build_legacy_plan('R2', omit_management=True)
        server = plan.server_classes.get()
        user = get_user_model().objects.create_user(username='rack-planner', is_superuser=True, is_staff=True)
        self.client.force_login(user)
        path = reverse('plugins:netbox_hedgehog:planserverconnection_add')
        detail = self.client.get(server.get_absolute_url())
        self.assertContains(detail, f'{path}?server_class={server.pk}')
        other = TopologyPlan.objects.create(name='separate-827')
        hosts = PlanServerClass.objects.create(
            plan=other, server_class_id='separate', quantity=1, server_device_type=server.server_device_type,
        )
        PlanServerNIC.objects.create(
            server_class=hosts, nic_id='other-nic', module_type=server.nics.get(nic_id='mgmt').module_type,
        )
        switch = PlanSwitchClass.objects.create(
            plan=other, switch_class_id='other-leaf', fabric_name='other', hedgehog_role='server-leaf',
            device_type_extension=plan.switch_classes.get(switch_class_id='l').device_type_extension,
        )
        SwitchPortZone.objects.create(switch_class=switch, zone_type='oob', zone_name='other-zone', port_spec='1')
        unscoped = self.client.get(path)
        self.assertEqual(unscoped.status_code, 200)
        for field in ('nic', 'target_zone'):
            self.assertFalse(unscoped.context['form'].fields[field].queryset.exists())
        form = self.client.get(path, {'server_class': server.pk})
        self.assertEqual(form.status_code, 200)
        self.assertEqual(str(form.context['form']['server_class'].value()), str(server.pk))
        fields = form.context['form'].fields
        self.assertCountEqual(fields['nic'].queryset, server.nics.all())
        self.assertCountEqual(fields['target_zone'].queryset, [
            plan.switch_classes.get(switch_class_id='l').port_zones.get(zone_type='oob'),
            plan.switch_classes.get(switch_class_id='a').port_zones.get(zone_type='server'),
        ])
        self.assertNotContains(form, 'other-nic')
        self.assertNotContains(form, 'other-zone')
        self.assertContains(form, 'l/oob')
        self.assertContains(form, 'mgmt')
        self.assertEqual(server.connections.count(), 1)
        response = self.client.post(path, {
            'server_class': server.pk, 'connection_id': 'management',
            'nic': server.nics.get(nic_id='mgmt').pk, 'port_index': 0,
            'ports_per_connection': 1, 'hedgehog_conn_type': 'unbundled',
            'distribution': 'same-switch', 'port_type': 'ipmi', 'speed': 1,
            'target_zone': plan.switch_classes.get(switch_class_id='l').port_zones.get(zone_type='oob').pk,
        })
        self.assertEqual(response.status_code, 302)
        saved = server.connections.get(connection_id='management')
        self.assertEqual((saved.nic.nic_id, saved.port_index, saved.port_type, str(saved.target_zone)),
                         ('mgmt', 0, 'ipmi', 'l/oob'))
        self.assertContains(self.client.get(saved.get_absolute_url()), 'mgmt')
