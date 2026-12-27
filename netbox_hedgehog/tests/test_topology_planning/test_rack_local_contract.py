"""DIET-827. Predictions from issue comment 8109449419, independent of the generator."""
import csv
import json
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml
from django.core.management import call_command
from django.test import TestCase

from dcim.models import Interface, Rack

from netbox_hedgehog.services.bom_export import get_plan_bom
from netbox_hedgehog.services.device_generator import DeviceGenerator
from netbox_hedgehog.services.yaml_generator import generate_yaml_for_plan
from netbox_hedgehog.utils.topology_calculations import update_plan_calculations

from .rack_local_fixture import build_plan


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


def _pairs(edges):
    """Disregard cable direction, retain multiplicity and both endpoints."""
    return sorted(tuple(sorted((a, b))) for a, b in edges)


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


class RackLocalFixtureControls(TestCase):
    """Exercise real existing paths with the policy explicitly OFF."""

    def test_r2_legacy_forced_count(self):
        plan = build_plan('R2', policy=False)
        result = update_plan_calculations(plan)
        self.assertEqual(result['errors'], [])
        self.assertEqual(result['summary']['l']['calculated'], 2)
        leaf = plan.switch_classes.get(switch_class_id='l')
        leaf.override_quantity = 3
        leaf.save()
        self.assertEqual(update_plan_calculations(plan)['errors'], [])
        DeviceGenerator(plan).generate_all()
        document, csv_edges = _export(plan)
        expected = _pairs(LEGACY + MGMT_UPLINKS + FRONTEND)
        self.assertEqual(len({end for pair in expected for end in pair}), 44)
        self.assertEqual(_pairs(_inventory_edges(document)), expected)
        self.assertEqual(_pairs(csv_edges), expected)
        self.assertNotEqual(expected, _pairs(LOCAL + MGMT_UPLINKS + FRONTEND))
        self.assertCountEqual(
            [(row.hedgehog_class, row.quantity) for row in get_plan_bom(plan).base_device_items],
            [('h', 7), ('l', 3), ('a', 1), ('m', 2), ('f', 2)],
        )
        self.assertCountEqual(
            [(d['name'], d['rack'], d['position'], d['face']) for d in document['devices']],
            [(h, rack, u, 'front') for h, (rack, u, *_) in HOSTS.items()] +
            [(name, None, None, None) for name in
             ('l-01', 'l-02', 'l-03', 'a-01', 'm-01', 'm-02', 'f-01', 'f-02')],
        )
        self.assertCountEqual(
            Rack.objects.filter(custom_field_data__hedgehog_plan_id=str(plan.pk))
            .values_list('name', 'u_height', 'starting_unit'),
            [('rack-00', 42, 1), ('rack-01', 42, 1), ('rack-02', 42, 1)],
        )
        self.assertEqual(_pairs(_yaml_edges(generate_yaml_for_plan(plan, fabric='frontend'))),
                         _pairs(FRONTEND))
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

    def test_n2_legacy_total_fits_by_crossing_a_rack_boundary(self):
        plan = build_plan('N2', policy=False)
        result = update_plan_calculations(plan)
        self.assertEqual(result['errors'], [])
        self.assertEqual(result['summary']['l']['effective'], 2)
        DeviceGenerator(plan).generate_all()
        document, csv_edges = _export(plan)
        expected = _pairs([
            ('h-01/mgmt-p0', 'l-01/E1/1'), ('h-02/mgmt-p0', 'l-01/E1/2'),
            ('h-03/mgmt-p0', 'l-02/E1/1'), ('h-04/mgmt-p0', 'l-02/E1/2'),
        ] + FRONTEND[:4] + FRONTEND[-2:] + MGMT_UPLINKS[:4])
        self.assertEqual(_pairs(_inventory_edges(document)), expected)
        self.assertEqual(_pairs(csv_edges), expected)
