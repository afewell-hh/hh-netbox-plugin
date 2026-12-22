"""Canonical backend endpoint acceptance; no optical/procurement qualification.

Expected host endpoints and selected hardware come from authored case intent.
Switch lane ordering is not invented: test permitted bounds and exclusivity.
Run explicitly with the slow tag; this is not in the PR-tier label list.
"""
from collections import Counter, defaultdict
from io import StringIO
import json
import re

import yaml
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.test import TestCase, tag
from dcim.models import (Cable, CableTermination, Device, Interface, InterfaceTemplate,
                         Module, ModuleBay, ModuleBayTemplate, ModuleType)

from netbox_hedgehog.models.topology_planning import TopologyPlan
from netbox_hedgehog.services.bom_export import get_plan_bom
from netbox_hedgehog.services.yaml_generator import generate_yaml_for_plan
from netbox_hedgehog.test_cases.loader import load_case


@tag('slow', 'regression')
class BackendLinkAcceptanceTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.catalog_before = cls.nic_catalog_snapshot()
        cls.case = load_case('ux_case_128gpu_odd_ports')
        call_command('setup_case_128gpu_odd_ports', '--clean', '--generate', stdout=StringIO())
        cls.catalog_after = cls.nic_catalog_snapshot()
        cls.plan = TopologyPlan.objects.get(name='UX Case 128GPU Odd Ports')
        cls.host_class = next(row for row in cls.case['server_classes']
                              if row['server_class_id'] == 'gpu-with-backend')
        cls.rails = [row for row in cls.case['server_connections']
                     if row['server_class'] == 'gpu-with-backend'
                     and row['connection_id'].startswith('be-rail-')]
        cls.nic_defs = {row['nic_id']: row for row in cls.case['server_nics']
                        if row['server_class'] == 'gpu-with-backend'}
        cls.module_defs = {row['id']: row for row in cls.case['reference_data']['module_types']}
        cls.manufacturers = {row['id']: row['slug']
                             for row in cls.case['reference_data']['manufacturers']}
        cls.zone = next(row for row in cls.case['switch_port_zones']
                        if row['switch_class'] == 'be-rail-leaf'
                        and row['zone_name'] == 'be-leaf-downlinks')
        cls.breakout = next(row for row in cls.case['reference_data']['breakout_options']
                            if row['id'] == cls.zone['breakout_option'])
        cls.host_names = {f'gpu-with-backend-{n:03d}'
                          for n in range(1, cls.host_class['quantity'] + 1)}
        cls.leaf_names = {f'be-rail-leaf-{n:02d}' for n in range(1, 5)}
        cls.expected = {}
        for host in cls.host_names:
            for rail in cls.rails:
                nic = cls.module_defs[cls.nic_defs[rail['nic']]['module_type']]
                template = nic['interface_templates'][rail['port_index']]
                cls.expected[(host, f"{rail['nic']}-{template['name']}")] = rail

        cls.devices = {d.pk: d for d in Device.objects.filter(
            custom_field_data__hedgehog_plan_id=str(cls.plan.pk))}
        cls.interfaces = {i.pk: i for i in Interface.objects.filter(device_id__in=cls.devices)}
        cls.modules = list(Module.objects.filter(device_id__in=cls.devices).select_related(
            'module_bay', 'module_type', 'module_type__manufacturer'))
        cls.modules_by_id = {m.pk: m for m in cls.modules}
        cables = Cable.objects.filter(custom_field_data__hedgehog_plan_id=str(cls.plan.pk))
        cls.cable_ids = list(cables.values_list('pk', flat=True))
        terms = defaultdict(list)
        interface_type = ContentType.objects.get_for_model(Interface).pk
        for term in CableTermination.objects.filter(cable_id__in=cls.cable_ids):
            if term.termination_type_id != interface_type:
                raise AssertionError(f'Non-interface cable termination: {term.pk}')
            terms[(term.cable_id, term.cable_end)].append(term.termination_id)
        cls.rows = []
        for cable_id in cls.cable_ids:
            a, b = terms[(cable_id, 'A')], terms[(cable_id, 'B')]
            if len(a) != 1 or len(b) != 1:
                raise AssertionError(f'Expected two single cable endpoints: {cable_id}')
            cls.rows.append((cable_id, cls.interfaces[a[0]], cls.interfaces[b[0]]))
        cls.backend = []
        for cable_id, a, b in cls.rows:
            if (cls.endpoint(a) in cls.expected or
                    (cls.endpoint(a)[0] in cls.host_names and cls.endpoint(b)[0] in cls.leaf_names)):
                cls.backend.append((cable_id, a, b))
            if (cls.endpoint(b) in cls.expected or
                    (cls.endpoint(b)[0] in cls.host_names and cls.endpoint(a)[0] in cls.leaf_names)):
                cls.backend.append((cable_id, b, a))

        cls.before = cls.inventory_snapshot()
        cls.documents = list(yaml.safe_load_all(generate_yaml_for_plan(cls.plan, fabric='backend')))
        cls.bom = get_plan_bom(cls.plan, include_links=True)
        cls.after = cls.inventory_snapshot()

    @staticmethod
    def nic_catalog_snapshot():
        # Both are existing seeded entries. The case revision selects the exact
        # SKU; it must not relabel the generic NIC or rewrite either capability.
        result = {}
        for manufacturer, model in [('nvidia', 'ConnectX-7 (Single-Port)'),
                                    ('supermicro', 'AOC-CX766003N-SQ0')]:
            module_type = ModuleType.objects.get(manufacturer__slug=manufacturer, model=model)
            result[(manufacturer, model)] = {
                'module_type': ModuleType.objects.filter(pk=module_type.pk).values(
                    'pk', 'manufacturer_id', 'model', 'part_number', 'profile_id', 'attribute_data').get(),
                'interfaces': list(InterfaceTemplate.objects.filter(module_type=module_type)
                                   .order_by('pk').values()),
            }
            # Only the static SKU is guaranteed bootstrapped cages. Legacy
            # generic cages may be created on first plan use; that is not an
            # intrinsic capability rewrite. Preserve the static SKU's cages.
            if manufacturer == 'supermicro':
                result[(manufacturer, model)]['cages'] = list(
                    ModuleBayTemplate.objects.filter(module_type=module_type)
                    .order_by('pk').values())
        return result

    def test_existing_nic_catalog_capabilities_are_not_rewritten(self):
        for identity, entry in self.catalog_before.items():
            with self.subTest(identity=identity):
                self.assertEqual(len(entry['interfaces']), 1)
                if identity[0] == 'supermicro':
                    self.assertTrue(entry['cages'], 'Static SKU cages must exist before generation')
        self.assertEqual(self.catalog_before, self.catalog_after)

    def test_backend_uses_explicit_400g_osfp_nic_revision(self):
        # Independently specified by #799 and the exact manufacturer's SKU;
        # neither requested speed nor the case file is the capability oracle.
        self.assertEqual(len(self.backend), 256)
        actual = Counter(
            (self.modules_by_id[host.module_id].module_type.manufacturer.slug,
             self.modules_by_id[host.module_id].module_type.model, host.type)
            for _, host, _ in self.backend
        )
        self.assertEqual(actual, Counter({
            ('supermicro', 'AOC-CX766003N-SQ0', '400gbase-x-osfp'): 256,
        }))

    @classmethod
    def endpoint(cls, interface):
        return cls.devices[interface.device_id].name, interface.name

    @classmethod
    def inventory_snapshot(cls):
        device_ids = Device.objects.filter(
            custom_field_data__hedgehog_plan_id=str(cls.plan.pk)).values_list('pk', flat=True)
        cable_ids = Cable.objects.filter(
            custom_field_data__hedgehog_plan_id=str(cls.plan.pk)).values_list('pk', flat=True)
        querysets = {
            'devices': Device.objects.filter(pk__in=device_ids),
            'interfaces': Interface.objects.filter(device_id__in=device_ids),
            'modules': Module.objects.filter(device_id__in=device_ids),
            'bays': ModuleBay.objects.filter(device_id__in=device_ids),
            'cables': Cable.objects.filter(custom_field_data__hedgehog_plan_id=str(cls.plan.pk)),
            'terminations': CableTermination.objects.filter(cable_id__in=cable_ids),
        }
        return {name: list(query.order_by('pk').values()) for name, query in querysets.items()}

    def test_authored_endpoints_have_one_cable_and_permitted_rail_destination(self):
        self.assertEqual(self.host_class['quantity'], 32)
        self.assertEqual(len(self.rails), 8)
        self.assertCountEqual([r['rail'] for r in self.rails], range(8))
        self.assertEqual(len(self.expected), 256)
        self.assertEqual({d.name for d in self.devices.values()
                          if d.custom_field_data.get('hedgehog_class') == 'gpu-with-backend'},
                         self.host_names)
        self.assertEqual({d.name for d in self.devices.values()
                          if d.custom_field_data.get('hedgehog_class') == 'be-rail-leaf'},
                         self.leaf_names)
        self.assertEqual(Counter(self.endpoint(host) for _, host, _ in self.backend),
                         Counter({endpoint: 1 for endpoint in self.expected}))
        self.assertEqual(len({cable_id for cable_id, _, _ in self.backend}), 256)
        for _, host, switch in self.backend:
            rail = self.expected[self.endpoint(host)]
            with self.subTest(endpoint=self.endpoint(host)):
                self.assertEqual(rail['port_index'], 0)
                self.assertEqual(rail['ports_per_connection'], 1)
                self.assertEqual(rail['speed'], 400)
                self.assertEqual(rail['target_zone'], 'be-rail-leaf/be-leaf-downlinks')
                self.assertEqual(self.endpoint(switch)[0], f"be-rail-leaf-{rail['rail'] // 2 + 1:02d}")
                # Link intent and observed metadata remain separate. The exact
                # SKU/type contract is asserted in its own revision-specific row.
                self.assertTrue(switch.type.startswith('400g'), switch.type)

    def test_endpoint_nic_and_cage_modules_match_selected_intent(self):
        self.assertEqual(len(self.backend), 256)
        for _, host, switch in self.backend:
            rail = self.expected[self.endpoint(host)]
            with self.subTest(endpoint=self.endpoint(host)):
                self.assertIn(host.module_id, self.modules_by_id)
                nic = self.modules_by_id[host.module_id]
                self.assertEqual(nic.device_id, host.device_id)
                self.assertEqual(nic.module_bay.name, rail['nic'])
                self.assertIsNone(nic.module_bay.module_id)
                self.assertIsNone(nic.module_bay.parent_id)
                self.assert_module_type(nic, self.nic_defs[rail['nic']]['module_type'])
                # This authored single-port NIC uses legacy cage-0, not a shared
                # mapped layout. Fail explicitly if that input assumption changes.
                self.assertFalse((nic.module_type.attribute_data or {}).get('hnp_nic_cage_map'))
                host_optics = [m for m in self.modules if m.device_id == host.device_id
                               and m.module_bay.module_id == nic.pk
                               and m.module_bay.name == 'cage-0']
                self.assertEqual(len(host_optics), 1)
                # Legacy ownership is through module_id; mapped-cage parent
                # rules are not an acceptance requirement for this template.
                self.assertEqual(host_optics[0].module_bay.device_id, host.device_id)
                self.assert_module_type(host_optics[0], rail['transceiver_module_type'])
                match = re.fullmatch(r'E1/(\d+)/(\d+)', switch.name)
                self.assertIsNotNone(match, switch.name)
                switch_optics = [m for m in self.modules if m.device_id == switch.device_id
                                 and m.module_bay.module_id is None
                                 and m.module_bay.name == f'E1/{match[1]}']
                self.assertEqual(len(switch_optics), 1)
                self.assertIsNone(switch_optics[0].module_bay.parent_id)
                self.assert_module_type(switch_optics[0], self.zone['transceiver_module_type'])

    def assert_module_type(self, module, reference):
        expected = self.module_defs[reference]
        self.assertEqual((module.module_type.manufacturer.slug, module.module_type.model),
                         (self.manufacturers[expected['manufacturer']], expected['model']))

    def test_switch_lanes_are_in_bounds_and_do_not_collide_with_other_cables(self):
        self.assertEqual(self.zone['port_spec'], '1-33')
        self.assertEqual(self.breakout['logical_ports'], 2)
        self.assertEqual(self.breakout['logical_speed'], 400)
        self.assertEqual(len(self.backend), 256)
        for _, _, switch in self.backend:
            match = re.fullmatch(r'E1/(\d+)/(\d+)', switch.name)
            self.assertIsNotNone(match, switch.name)
            self.assertIn(int(match[1]), range(1, 34))
            self.assertIn(int(match[2]), (1, 2))
        occupied = defaultdict(list)
        for cable_id, a, b in self.rows:
            for interface in (a, b):
                if self.endpoint(interface)[0] not in self.leaf_names:
                    continue
                match = re.fullmatch(r'E1/(\d+)(?:/(\d+))?', interface.name)
                self.assertIsNotNone(match, interface.name)
                occupied[(interface.device_id, int(match[1]))].append(
                    (int(match[2]) if match[2] else None, cable_id))
        self.assertTrue(occupied)
        for cage, uses in occupied.items():
            with self.subTest(cage=cage):
                lanes = [lane for lane, _ in uses]
                self.assertEqual(len(lanes), len(set(lanes)), uses)
                if None in lanes:
                    self.assertEqual(len(lanes), 1, 'Whole cage overlaps a breakout lane')

    def test_backend_yaml_preserves_endpoint_pair_multiplicity(self):
        connections = [d for d in self.documents if d and d.get('kind') == 'Connection']
        names = [d['metadata']['name'] for d in connections]
        self.assertEqual(len(names), len(set(names)))
        pairs = []
        for doc in connections:
            if 'unbundled' in doc['spec']:
                link = doc['spec']['unbundled']['link']
                pairs.append((link['server']['port'], link['switch']['port']))
        expected = Counter((f'{self.endpoint(host)[0]}/{host.name}',
                            f'{self.endpoint(switch)[0]}/{switch.name}')
                           for _, host, switch in self.backend)
        self.assertEqual(sum(expected.values()), 256)
        self.assertEqual(Counter(pairs), expected)

    def test_physical_bom_preserves_cable_identity_and_unknown_media(self):
        cable_ids = [cable_id for cable_id, _, _ in self.backend]
        self.assertEqual(len(cable_ids), 256)
        items = [item for item in self.bom.link_items if item.cable_id in cable_ids]
        self.assertCountEqual([item.cable_id for item in items], cable_ids)
        endpoints = {cable_id: Counter([self.endpoint(a), self.endpoint(b)])
                     for cable_id, a, b in self.backend}
        for item in items:
            with self.subTest(cable_id=item.cable_id):
                self.assertEqual(Counter([(item.a_device, item.a_interface),
                                          (item.b_device, item.b_interface)]), endpoints[item.cable_id])
                self.assertEqual(item.fabric, 'backend')
                self.assertEqual(item.link_class, 'host-switch')
                self.assertIn(item.classification, ('unclassified', 'declared_fiber', 'integrated_assembly'))
                if item.classification == 'unclassified':
                    self.assertTrue(item.reason)
                    self.assertIsNone(item.additional_assembly_quantity)
                else:
                    self.assertFalse(item.reason)
                    self.assertIn(item.additional_assembly_quantity, (0, 1))
        # Classification/quantity fields are observed consistency evidence,
        # not an independent media-selection or procurement oracle.
        print('BACKEND_LINK_ACCEPTANCE ' + json.dumps({
            'cables': len(cable_ids),
            'authored_link_speed_gbps': 400,
            'observed_host_interface_types': dict(Counter(host.type for _, host, _ in self.backend)),
            'classifications': dict(Counter(i.classification for i in items)),
            'unclassified_reasons': dict(Counter(i.reason for i in items if i.classification == 'unclassified')),
            'known_additional_assemblies': sum(i.additional_assembly_quantity for i in items
                                              if i.additional_assembly_quantity is not None),
            'unknown_assembly_quantities': sum(i.additional_assembly_quantity is None for i in items),
        }, sort_keys=True))

    def test_export_and_bom_reads_do_not_mutate_inventory(self):
        self.assertEqual(self.before, self.after)
