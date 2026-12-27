"""Physical link quantities through real model relationships and the export command.

Fictional declared geometry; these tests do not qualify hardware or a workbook.
"""
import csv
import json
import tempfile
from io import StringIO
from pathlib import Path

from dcim.models import Cable, Interface, InterfaceTemplate, Module, ModuleBay, ModuleType, ModuleTypeProfile
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase

from netbox_hedgehog.models.topology_planning import BreakoutOption, PlanServerClass, PlanServerNIC
from netbox_hedgehog.services.device_generator import DeviceGenerator
from netbox_hedgehog.services.bom_export import get_plan_bom, render_bom_csv
from netbox_hedgehog.services.physical_link_bom import classify_link, group_links, render_links_csv, resolve_cage
from netbox_hedgehog.tests.test_topology_planning.test_bom_export import _BOMFixtureMixin


def declared_endpoint(module_id=10, lane=0, medium='SMF', twin=False):
    return {'device': 'example', 'interface': f'p{lane}', 'module_id': module_id,
            'lane': lane, 'speed_gbps': 400,
            'attributes': {'medium': medium, 'connector': 'Dual MPO-12' if twin else 'MPO-12',
                           'breakout_topology': '2x400g' if twin else '1x400g',
                           'optical_lane_pattern': 'DR8' if twin else 'DR4'}}


class LinkDeclarationTests(SimpleTestCase):
    def test_twin_optic_counts_two_distinct_cable_assemblies(self):
        items = [classify_link(n+1, 'example-fabric', 'host-switch',
                               declared_endpoint(lane=n, twin=True), declared_endpoint(20+n)) for n in range(2)]
        grouped = group_links(items)
        self.assertEqual(len(grouped), 1)
        self.assertEqual(grouped[0]['quantity'], 2)
        self.assertEqual(grouped[0]['additional_assembly_quantity'], 2)
        self.assertEqual(grouped[0]['cable_ids'], [1, 2])
        self.assertEqual(len(list(csv.DictReader(StringIO(render_links_csv(items))))), 2)

    def test_unknown_and_conflicting_media_never_guessed(self):
        good = declared_endpoint()
        for other in [dict(good, attributes={}), dict(good, attributes=[]), declared_endpoint(medium='MMF'),
                      dict(good, speed_gbps=200), dict(good, lane=4),
                      dict(good, attributes={'medium': 'SMF', 'connector': 'LC'})]:
            with self.subTest(other=other):
                item = classify_link(1, 'example-fabric', 'host-switch', good, other)
                self.assertEqual(item.classification, 'unclassified')
                self.assertIsNone(item.additional_assembly_quantity)
                self.assertTrue(item.reason)

    def test_present_nonstring_breakout_never_infers_fiber_quantity(self):
        for value in (None, False, True, 0, 1, 1.5, [], ['1x400g'], {}, {'mode': '1x400g'}):
            for side in (0, 1):
                with self.subTest(value=value, side=side):
                    endpoints = [declared_endpoint(10), declared_endpoint(20)]
                    endpoints[side]['attributes']['breakout_topology'] = value
                    item = classify_link(1, 'example-fabric', 'host-switch', *endpoints)
                    self.assertEqual(item.classification, 'unclassified')
                    self.assertIsNone(item.additional_assembly_quantity)
                    self.assertEqual(item.reason, 'invalid_breakout_type')

    def test_present_nonstring_breakout_never_infers_integrated_quantity(self):
        for kind in ('DAC', 'ACC', 'AOC'):
            for value in (None, False, True, 0, 1, 1.5, [], ['1x400g'], {}, {'mode': '1x400g'}):
                for side in (0, 1):
                    with self.subTest(kind=kind, value=value, side=side):
                        endpoints = [dict(declared_endpoint(n), attributes={
                            'medium': kind, 'breakout_topology': '1x400g'}) for n in (10, 20)]
                        endpoints[side]['attributes']['breakout_topology'] = value
                        item = classify_link(1, 'example-fabric', 'host-switch', *endpoints, {10})
                        self.assertEqual(item.classification, 'unclassified')
                        self.assertIsNone(item.additional_assembly_quantity)
                        self.assertEqual(item.reason, 'invalid_breakout_type')

    def test_string_and_omitted_breakout_contracts_preserved(self):
        for kind in ('SMF', 'DAC', 'ACC', 'AOC'):
            for mode in ('omitted', '', '  ', '1x400g', '1X400G'):
                with self.subTest(kind=kind, mode=mode):
                    endpoints = [declared_endpoint(n) for n in (10, 20)]
                    for endpoint in endpoints:
                        endpoint['attributes']['medium'] = kind
                        if mode == 'omitted':
                            del endpoint['attributes']['breakout_topology']
                        else:
                            endpoint['attributes']['breakout_topology'] = mode
                    item = classify_link(1, 'example-fabric', 'host-switch', *endpoints)
                    self.assertEqual(item.classification, 'declared_fiber' if kind == 'SMF' else 'integrated_assembly')
                    self.assertEqual(item.additional_assembly_quantity, 1)
            for mode in ('1x', 'garbage', '1x200g'):
                with self.subTest(kind=kind, invalid_mode=mode):
                    endpoints = [declared_endpoint(n) for n in (10, 20)]
                    for endpoint in endpoints:
                        endpoint['attributes'].update(medium=kind, breakout_topology=mode)
                    item = classify_link(1, 'example-fabric', 'host-switch', *endpoints)
                    self.assertEqual(item.classification, 'unclassified')
                    self.assertIsNone(item.additional_assembly_quantity)

    def test_real_naming_rule_legacy_and_shared_lane_paths(self):
        self.assertEqual(resolve_cage('nic-p1', nic_slot='nic', template_names=['p0', 'p1']), ('cage-1', 0, ''))
        self.assertEqual(resolve_cage('nic-p1', nic_slot='nic', template_names=['p0', 'p1'],
                                     layout_ports=[('shared', 0), ('shared', 1)]), ('shared', 1, ''))
        self.assertEqual(resolve_cage('E1/1/2'), ('E1/1', 1, ''))
        self.assertEqual(resolve_cage('E1/1/wrong')[2], 'unknown_switch_lane')

    def test_existing_integrated_assembly_is_not_added_twice(self):
        a = dict(declared_endpoint(10), attributes={'medium': 'DAC'})
        b = dict(declared_endpoint(20), attributes={'medium': 'DAC'})
        counted = classify_link(1, 'example-fabric', 'host-switch', a, b, {10})
        self.assertEqual(counted.additional_assembly_quantity, 0)
        self.assertEqual(counted.represented_module_ids, (10,))
        suppressed = classify_link(2, 'example-fabric', 'switch-switch', a, b, set())
        self.assertEqual(suppressed.additional_assembly_quantity, 1)
        conflict = classify_link(3, 'example-fabric', 'host-host', a, b, {10, 20})
        self.assertIsNone(conflict.additional_assembly_quantity)


class PhysicalLinkExportTests(_BOMFixtureMixin, TestCase):
    def setUp(self):
        self.plan = self._make_plan_generated('physical-link-fixture')
        self.host = self._server(self.plan, 'physical-host')
        self.switches = [self._switch(self.plan, f'physical-leaf-{n}') for n in range(2)]
        for switch in self.switches:
            switch.custom_field_data = dict(switch.custom_field_data, hedgehog_fabric='example-fabric')
            switch.save()
        BreakoutOption.objects.get_or_create(breakout_id='2x400g', defaults={
            'from_speed': 800, 'logical_ports': 2, 'logical_speed': 400})
        profile = ModuleTypeProfile.objects.create(name='link-bom-nic-map', schema={
            'type': 'object', 'properties': {'hnp_nic_cage_map': {'type': 'object'}}})
        nic_type = ModuleType.objects.create(manufacturer=self.mfr, model='link-bom-shared-nic',
            profile=profile, attribute_data={'hnp_nic_cage_map': {
                'version': 1, 'ports': [{'cage': 'shared', 'logical_lane': i} for i in range(2)],
                'cages': {'shared': {'breakout_id': '2x400g'}}}})
        for n in range(2):
            InterfaceTemplate.objects.create(module_type=nic_type, name=f'p{n}', type='400gbase-dr4')
        server_class = PlanServerClass.objects.create(plan=self.plan, server_class_id='link-host', server_device_type=self.server_dt, quantity=1)
        nic_def = PlanServerNIC.objects.create(server_class=server_class, nic_id='network', module_type=nic_type)
        self.nic = DeviceGenerator(self.plan, site=self.site)._create_module_for_nic(self.host, nic_def)
        self.optic_type = ModuleType.objects.create(manufacturer=self.mfr_xcvr, model='link-bom-twin-optic',
            attribute_data=declared_endpoint(twin=True)['attributes'])
        bay = ModuleBay.objects.create(device=self.host, module=self.nic, parent=self.nic.module_bay, name='shared')
        self.host_optic = Module.objects.create(device=self.host, module_bay=bay, module_type=self.optic_type)
        self.cables = []
        for n, switch in enumerate(self.switches):
            host_if = Interface.objects.get(device=self.host, module=self.nic, name=f'network-p{n}')
            self._install_switch_xcvr(switch, 'E1/1', self.optic_type)
            switch_if = Interface.objects.create(device=switch, name='E1/1/2', type='400gbase-x-qsfpdd')
            self.cables.append(Cable.objects.create(a_terminations=[host_if], b_terminations=[switch_if],
                status='connected', custom_field_data={'hedgehog_plan_id': str(self.plan.pk)}))

    def test_link_collection_rechecks_saved_rack_evidence(self):
        from django.core.exceptions import ValidationError
        from netbox_hedgehog.models.topology_planning import GenerationState
        from netbox_hedgehog.services.physical_link_bom import collect_plan_links

        links = collect_plan_links(self.plan, set())
        self.assertCountEqual([link.cable_id for link in links], [c.pk for c in self.cables])
        state = self.plan.generation_state
        marked = {**state.snapshot, 'rack_policy_drafts': []}
        self.assertEqual(GenerationState.objects.filter(pk=state.pk).update(snapshot=marked), 1)
        with self.assertRaisesRegex(ValidationError, 'rack-local evidence'):
            collect_plan_links(self.plan, set())

    def test_real_shared_nic_and_lane2_switch_cages_preserve_inventory(self):
        before = get_plan_bom(self.plan)
        before_csv = render_bom_csv(before)
        modules = list(Module.objects.order_by('pk').values('pk', 'module_bay_id', 'module_type_id'))
        cable_rows = list(Cable.objects.order_by('pk').values('pk', 'type'))
        after = get_plan_bom(self.plan, include_links=True)
        self.assertEqual(after.base_device_items, before.base_device_items)
        self.assertEqual(after.line_items, before.line_items)
        self.assertEqual(render_bom_csv(after), before_csv)
        self.assertEqual(len(after.link_items), 2)
        self.assertEqual({x.cable_id for x in after.link_items}, {c.pk for c in self.cables})
        self.assertTrue(all(x.classification == 'declared_fiber' for x in after.link_items))
        self.assertEqual(sum(x.additional_assembly_quantity for x in after.link_items), 2)
        self.assertEqual(list(Module.objects.order_by('pk').values('pk', 'module_bay_id', 'module_type_id')), modules)
        self.assertEqual(list(Cable.objects.order_by('pk').values('pk', 'type')), cable_rows)

    def test_other_plan_cables_excluded_and_missing_optic_visible(self):
        other = self._make_plan_generated('unrelated-link-fixture')
        Cable.objects.filter(pk=self.cables[1].pk).update(custom_field_data={'hedgehog_plan_id': str(other.pk)})
        Module.objects.filter(pk=self.host_optic.pk).delete()
        items = get_plan_bom(self.plan, include_links=True).link_items
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].cable_id, self.cables[0].pk)
        self.assertEqual(items[0].classification, 'unclassified')
        self.assertIsNone(items[0].additional_assembly_quantity)
        self.assertEqual(items[0].reason, 'missing_or_ambiguous_optic')

    def test_invalid_present_nic_map_does_not_fall_back(self):
        ModuleType.objects.filter(pk=self.nic.module_type_id).update(attribute_data={'hnp_nic_cage_map': {'version': 9}})
        items = get_plan_bom(self.plan, include_links=True).link_items
        self.assertEqual(len(items), 2)
        self.assertTrue(all(x.reason == 'invalid_nic_cage_layout' for x in items))
        self.assertTrue(all(x.additional_assembly_quantity is None for x in items))

    def test_integrated_modules_reconcile_with_existing_bom_suppression(self):
        host = self._server(self.plan, 'assembly-host')
        switch = self._switch(self.plan, 'assembly-switch')
        switch.custom_field_data = dict(switch.custom_field_data, hedgehog_fabric='example-fabric')
        switch.save()
        nic_type = ModuleType.objects.create(manufacturer=self.mfr, model='assembly-nic')
        InterfaceTemplate.objects.create(module_type=nic_type, name='p0', type='400gbase-dr4')
        nic = self._install_nic(host, 'assembly', nic_type)
        host_if = Interface.objects.get(device=host, module=nic, name='p0')
        host_if.name = 'assembly-p0'
        host_if.save()
        optic = self._install_nested_xcvr(host, nic, 'cage-0', self.xcvr_mt_dac)
        self._install_switch_xcvr(switch, 'E1/1', self.xcvr_mt_dac)
        switch_if = Interface.objects.create(device=switch, name='E1/1', type='400gbase-x-qsfpdd')
        cable = Cable.objects.create(a_terminations=[host_if], b_terminations=[switch_if],
            status='connected', custom_field_data={'hedgehog_plan_id': str(self.plan.pk)})
        bom = get_plan_bom(self.plan, include_links=True)
        item = next(x for x in bom.link_items if x.cable_id == cable.pk)
        self.assertEqual(bom.suppressed_switch_cable_assembly_count, 1)
        self.assertEqual(item.classification, 'integrated_assembly')
        self.assertEqual(item.additional_assembly_quantity, 0)
        self.assertEqual(item.represented_module_ids, (optic.pk,))

    def test_switch_switch_dac_adds_one_when_both_modules_suppressed(self):
        ports = []
        for switch in self.switches:
            self._install_switch_xcvr(switch, 'E1/2', self.xcvr_mt_dac)
            ports.append(Interface.objects.create(device=switch, name='E1/2', type='400gbase-x-qsfpdd'))
        cable = Cable.objects.create(a_terminations=[ports[0]], b_terminations=[ports[1]],
            custom_field_data={'hedgehog_plan_id': str(self.plan.pk)})
        bom = get_plan_bom(self.plan, include_links=True)
        item = next(x for x in bom.link_items if x.cable_id == cable.pk)
        self.assertEqual(bom.suppressed_switch_cable_assembly_count, 2)
        self.assertEqual(item.additional_assembly_quantity, 1)
        self.assertEqual(item.represented_module_ids, ())

    def test_unclassified_export_is_null_json_and_blank_csv(self):
        Module.objects.filter(pk=self.host_optic.pk).delete()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'unknown.json'
            call_command('export_plan_bom', str(self.plan.pk), output=str(path), output_format='json', stdout=StringIO())
            rows = json.loads(path.read_text())['links']
            self.assertEqual(sum(x['quantity'] for x in rows), 2)
            self.assertTrue(all(x['additional_assembly_quantity'] is None for x in rows))
            path = Path(directory)/'unknown.csv'
            call_command('export_plan_bom', str(self.plan.pk), output=str(path), output_format='links-csv', stdout=StringIO())
            self.assertTrue(all(x['additional_assembly_quantity'] == '' for x in csv.DictReader(StringIO(path.read_text()))))

    def test_malformed_breakout_export_retains_unknown_and_inventory(self):
        # Persist a malformed legacy declaration: consumers cannot assume model validation ran.
        ModuleType.objects.filter(pk=self.optic_type.pk).update(attribute_data={
            'medium': 'SMF', 'connector': 'MPO-12', 'breakout_topology': []})
        Interface.objects.filter(device__in=self.switches).update(name='E1/1')

        def inventory():
            return {model.__name__: list(model.objects.order_by('pk').values())
                    for model in (ModuleType, Module, ModuleBay, Interface, Cable)}

        before = inventory()
        expected_ids = sorted(c.pk for c in self.cables)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'malformed.json'
            call_command('export_plan_bom', str(self.plan.pk), output=str(path),
                         output_format='json', stdout=StringIO())
            rows = json.loads(path.read_text())['links']
            self.assertEqual(sorted(i for row in rows for i in row['cable_ids']), expected_ids)
            self.assertTrue(all(row['classification'] == 'unclassified' for row in rows))
            self.assertTrue(all(row['reason'] == 'invalid_breakout_type' for row in rows))
            self.assertTrue(all(row['additional_assembly_quantity'] is None for row in rows))
            path = Path(directory) / 'malformed.csv'
            call_command('export_plan_bom', str(self.plan.pk), output=str(path),
                         output_format='links-csv', stdout=StringIO())
            rows = list(csv.DictReader(StringIO(path.read_text())))
            self.assertEqual(sorted(int(row['cable_id']) for row in rows), expected_ids)
            self.assertTrue(all(row['classification'] == 'unclassified' for row in rows))
            self.assertTrue(all(row['reason'] == 'invalid_breakout_type' for row in rows))
            self.assertTrue(all(row['additional_assembly_quantity'] == '' for row in rows))
        self.assertEqual(inventory(), before)

    def test_endpoint_outside_plan_is_unclassified(self):
        self.host.custom_field_data = {'hedgehog_plan_id': 'not-this-plan'}
        self.host.save()
        items = get_plan_bom(self.plan, include_links=True).link_items
        self.assertEqual(len(items), 2)
        self.assertTrue(all(x.reason == 'endpoint_outside_plan' for x in items))

    def test_bare_host_interface_is_not_mistaken_for_root_nic_optic(self):
        bare = Interface.objects.create(device=self.host, name='network', type='400gbase-dr4')
        switch_if = Interface.objects.create(device=self.switches[0], name='E1/3', type='400gbase-x-qsfpdd')
        self._install_switch_xcvr(self.switches[0], 'E1/3', self.xcvr_mt_mmf)
        cable = Cable.objects.create(a_terminations=[bare], b_terminations=[switch_if],
            custom_field_data={'hedgehog_plan_id': str(self.plan.pk)})
        item = next(x for x in get_plan_bom(self.plan, include_links=True).link_items if x.cable_id == cable.pk)
        self.assertEqual(item.reason, 'unmapped_host_interface')
        self.assertIsNone(item.additional_assembly_quantity)

    def test_public_command_json_links_and_link_csv_agree(self):
        before = get_plan_bom(self.plan)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'bom.json'
            call_command('export_plan_bom', str(self.plan.pk), output=str(path), output_format='json', stdout=StringIO())
            doc = json.loads(path.read_text())
            ids = [i for row in doc['links'] for i in row['cable_ids']]
            self.assertEqual(sorted(ids), sorted(c.pk for c in self.cables))
            self.assertEqual(sum(x['quantity'] for x in doc['links']), 2)
            self.assertEqual(sum(x['additional_assembly_quantity'] for x in doc['links']), 2)
            self.assertEqual(sum(x['quantity'] for x in doc['bom']), before.module_total_qty)
            csv_path = Path(directory)/'links.csv'
            call_command('export_plan_bom', str(self.plan.pk), output=str(csv_path), output_format='links-csv', stdout=StringIO())
            rows = list(csv.DictReader(StringIO(csv_path.read_text())))
            self.assertEqual(sorted(int(x['cable_id']) for x in rows), sorted(ids))
            old_csv_path = Path(directory)/'modules.csv'
            call_command('export_plan_bom', str(self.plan.pk), output=str(old_csv_path), output_format='csv', stdout=StringIO())
            self.assertEqual(old_csv_path.read_text(), render_bom_csv(before))
