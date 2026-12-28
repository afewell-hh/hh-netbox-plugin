"""Private #827 design comparisons. No accepted generation is written."""
from copy import deepcopy
from importlib import import_module
import json

from dcim.models import InterfaceTemplate, Site
from django.test import TestCase

from netbox_hedgehog.services._rack_footprint import inventory_rows
from netbox_hedgehog.services._rack_manifest import _matches_layout
from netbox_hedgehog.services.rack_transaction import proof
from netbox_hedgehog.utils.snapshot_builder import build_plan_snapshot

from . import test_rack_local_physical as physical
from .test_rack_local_boundaries import _observe_writes
from .test_rack_local_contract import FRONTEND, LOCAL, MGMT_UPLINKS
from .test_rack_local_manifest import _expected
from .test_rack_local_transaction import ScenarioInputs, _isolated_edit
from .test_rack_local_transaction_inventory import assert_physical


class RackDesignTests(ScenarioInputs, TestCase):
    def setUp(self):
        self.prepare()
        name = 'netbox_hedgehog.services._rack_design'
        try:
            self.reader = import_module(name)
        except ModuleNotFoundError as exc:
            if exc.name != name:
                raise
            self.fail('Missing private design projection. No comparison executed.')

    def current(self):
        with _observe_writes() as writes:
            result = self.reader.project(self.plan.pk)
        self.assertEqual(writes, [])
        self.assertEqual(result['kind'], 'local', result.get('errors'))
        snapshot = result['snapshot']
        self.assertEqual(json.loads(json.dumps(snapshot, allow_nan=False)), snapshot)
        return snapshot

    def test_reference(self):
        draft = build_plan_snapshot(self.plan)
        expected = _expected(self.plan, True)
        saved = self.current()
        self.assertNotIn('rack_policy_drafts', saved)
        self.assertIn('rack_policy_drafts', draft)
        local = saved['rack_local_v1']
        self.assertEqual(local['plan_id'], self.plan.pk)
        self.assertEqual(local['version'], 1)
        self.assertEqual(local['summary']['l'], dict(calculated=3, effective=3, override=None))
        self.assertEqual({row['switch_class_id']: row['effective_quantity'] for row in saved['switch_classes']},
                         dict(l=3, m=2, a=1, f=2))
        layout = local['layout']
        for key in ('mounts', 'free'):
            self.assertCountEqual(layout[key], expected[key])
        for key in ('ports', 'links', 'version'):
            self.assertEqual(layout[key], expected[key])
        self.assertEqual(len(layout['free']), 14)
        first, peer = local['links'][0]
        self.assertEqual((first['connection_id'], first['nic_id'], first['port_index'], first['speed']),
                         (self.management.pk, self.management.nic_id, 0, 1))
        self.assertEqual((peer['zone_id'], peer['physical_port'], peer['lane']),
                         (self.management.target_zone_id, 1, None))
        with _observe_writes() as writes:
            self.assertTrue(self.reader.matches(self.plan.pk, json.loads(json.dumps(saved))))
            self.assertFalse(self.reader.matches(self.plan.pk, draft))
        self.assertEqual(writes, [])
        self.assertEqual(build_plan_snapshot(self.plan), draft)

    def test_strict_saved_shape(self):
        good = self.current()
        for path, value in [
            (('version',), True), (('version',), 1.0), (('plan_id',), self.other.pk),
            (('links', 0, 0, 'lane'), False), (('links', 0, 0, 'port_index'), False),
            (('links', 0, 0, 'template_id'), -1), (('layout', 'links'), ()),
            (('layout', 'free'), None), (('layout', 'ports'), {1: [], 'a': None}),
            (('summary', 'l', 'effective'), float('nan')), (('extra',), 0),
        ]:
            with self.subTest(path=path):
                copy = deepcopy(good)
                cursor = copy['rack_local_v1']
                for key in path[:-1]:
                    cursor = cursor[key]
                cursor[path[-1]] = value
                self.assertFalse(self.reader.matches(self.plan.pk, copy))
        for path in [('links',), ('links', 0), ('placements',), ('racks',),
                     ('inputs', 'templates'), ('inputs', 'zones'), ('layout', 'free')]:
            with self.subTest(order=path):
                copy = deepcopy(good)
                items = copy['rack_local_v1']
                for key in path:
                    items = items[key]
                self.assertGreater(len(items), 1)
                items.reverse()
                self.assertFalse(self.reader.matches(self.plan.pk, copy))
                items[0] = items[1]
                self.assertFalse(self.reader.matches(self.plan.pk, copy))
                items.pop()
                self.assertFalse(self.reader.matches(self.plan.pk, copy))
        self.assertFalse(self.reader.matches(True, good))
        self.assertFalse(self.reader.matches(self.plan.pk, None))

    def test_resize_and_blank(self):
        seven = self.current()
        physical._write(self.server, quantity=6)
        six = self.current()
        layout = six['rack_local_v1']['layout']
        self.assertEqual(layout['links'], list(map(list, LOCAL[:6] + MGMT_UPLINKS[:4] + FRONTEND[:6] + FRONTEND[-2:])))
        self.assertEqual((len(layout['mounts']), len(layout['ports']), len(layout['free'])), (13, 50, 14))
        self.assertIn(['l-02', 'rack-01', 1, 'front'], layout['mounts'])
        self.assertFalse(self.reader.matches(self.plan.pk, seven))
        self.client.force_login(self.editor)
        self._choose(self.plan, '')
        pooled = build_plan_snapshot(self.plan)
        self.assertEqual(self.reader.project(self.plan.pk), dict(kind='pooled', snapshot=pooled))
        for saved in (pooled, six):
            self.assertFalse(self.reader.matches(self.plan.pk, saved))
        self.choose_local()
        self.assertEqual(self.current(), six)
        physical._write(self.server, quantity=7)
        self.assertEqual(self.current(), seven)

    def test_numeric_ordinals_and_spares(self):
        physical._ordering_draft(self.plan, self.inputs['ordering'])
        local = self.current()['rack_local_v1']
        layout = local['layout']
        self.assertCountEqual(layout['links'], list(map(list, physical._ten_edges(True))))
        self.assertEqual((len(layout['mounts']), len(layout['ports']), len(layout['free'])), (25, 132, 48))
        self.assertEqual([pair[0]['ordinal'] for pair in local['links'][:10]], list(range(1, 11)))
        self.assertEqual(layout['links'][28:30], [['l-10/E1/5', 'm-1/E1/10'], ['l-10/E1/6', 'm-2/E1/10']])
        self.assertIn('l-10/E1/4', layout['free'])
        spine = physical._switch(self.plan, 'm').device_type_extension.device_type_id
        self.assertEqual([p['name'] for p in local['inputs']['templates'] if p['device_type_id'] == spine],
                         [f'E1/{i}' for i in range(1, 11)])

    def test_graph_preserving_changes(self):
        original = self.current()
        switch = physical._switch(self.plan, 'l')
        physical._write(switch, calculated_quantity=99)
        self.assertEqual(original, self.current())
        template = self.plan.naming_templates.get(device_category='leaf')
        zone = self.management.target_zone
        for obj, fields in [(template, dict(pattern='{class}-{index:02}')),
                            (zone, dict(priority=zone.priority + 1))]:
            with self.subTest(fields=fields), _isolated_edit():
                physical._write(obj, **fields)
                self.assertEqual(original['rack_local_v1']['layout'], self.current()['rack_local_v1']['layout'])
                self.assertFalse(self.reader.matches(self.plan.pk, original))
        # Same names and media, different template identities, no delete.
        device = switch.device_type_extension.device_type
        p, q = [InterfaceTemplate.objects.get(device_type=device, name=f'E1/{n}') for n in (1, 2)]
        for port, name in ((p, 'temp'), (q, 'E1/1'), (p, 'E1/2')):
            physical._write(port, name=name)
        self.assertEqual(original['rack_local_v1']['layout'], self.current()['rack_local_v1']['layout'])
        self.assertFalse(self.reader.matches(self.plan.pk, original))

    def invalid(self, good):
        with _observe_writes() as writes:
            invalid = self.reader.project(self.plan.pk)
            self.assertEqual(set(invalid), {'kind', 'inputs', 'errors'})
            self.assertEqual(invalid['kind'], 'invalid')
            self.assertTrue(invalid['errors'])
            self.assertNotEqual(invalid['inputs'], good['rack_local_v1']['inputs'])
            self.assertFalse(self.reader.matches(self.plan.pk, good))
            self.assertFalse(self.reader.matches(self.plan.pk, invalid))
        self.assertEqual(writes, [])

    def test_short_racks_never_return_partial_layouts(self):
        good = self.current()
        physical._ports(self.plan, 'l', 'oob', [1, 2])
        for hosts, failures in ((7, 2), (4, 1)):
            with self.subTest(hosts=hosts):
                physical._write(self.server, quantity=hosts)
                self.invalid(good)
                result = self.reader.project(self.plan.pk)
                self.assertEqual(result['errors'], ['rack_local_capacity'] * failures)
                self.assertEqual(result['inputs']['servers'][0]['quantity'], hosts)

    def test_invalid_template_retains_its_identity(self):
        good = self.current()
        module = self.management.nic.module_type
        for name in ('²', 'p00'):
            with self.subTest(name=name), _isolated_edit():
                port = InterfaceTemplate.objects.create(module_type=module, name=name, type='1000base-t')
                invalid = self.reader.project(self.plan.pk)
                self.assertEqual(invalid['kind'], 'invalid')
                self.assertIn('templates', invalid['inputs'])
                self.assertIn((port.pk, name), [(t['id'], t['name']) for t in invalid['inputs']['templates']])
                self.assertEqual(invalid['errors'], ['rack_local_unsupported'])
                self.assertFalse(self.reader.matches(self.plan.pk, good))

    def test_invalid_and_geometry(self):
        good = self.current()
        codes = dict(wrong_access_medium='port', missing_access_template='port', wrong_nic_medium='port',
                     short_spine='spine', duplicate_rack='conflict', duplicate_leaf='conflict',
                     equal_override='conflict', membership_only='unsupported')
        self.assertEqual(set(codes), set(self.inputs['individual_changes_after_valid_opt_in']))
        for case, code in codes.items():
            with self.subTest(case=case), _isolated_edit():
                self._change(self.plan, case)
                self.invalid(good)
                self.assertEqual(set(self.reader.project(self.plan.pk)['errors']), {'rack_local_' + code})
        spine = physical._switch(self.plan, 'm').device_type_extension
        spare = InterfaceTemplate.objects.get(device_type=spine.device_type, name='E1/4')
        for obj, fields in [
            (self.management, dict(rack_policy='unknown')),
            (self.plan.naming_templates.get(device_category='leaf'), dict(pattern='{index[0]}')),
            (spare, dict(enabled=False)), (spare, dict(type='1000base-t')),
            (spine, dict(supported_breakouts=True)), (spine, dict(hedgehog_roles='spine')),
            (self.management.target_zone, dict(allocation_order=[True])),
            (self.server.server_device_type, dict(u_height=14)),
            (self.server.server_device_type, dict(u_height=15)),
        ]:
            with self.subTest(fields=fields), _isolated_edit():
                self.assertEqual(type(obj).objects.filter(pk=obj.pk).update(**fields), 1)
                self.invalid(good)
        physical._write(self.server.server_device_type, u_height=13)
        self.assertEqual(self.current()['rack_local_v1']['racks'][0]['host_positions'], [30, 17, 4])

    def test_projection_against_rollback_inventory(self):
        InterfaceTemplate.objects.create(module_type=self.management.nic.module_type, name='p1', type='1000base-t')
        start = self.current()
        with proof(plan_id=self.plan.pk, actor_id=self.user.pk) as scope:
            for index in (0, 1, 0):
                physical._write(self.management, port_index=index)
                predicted = self.current()
                self.assertEqual(predicted == start, index == 0)
                layout = predicted['rack_local_v1']['layout']
                self.assertIn(f'h-01/mgmt-p{1 - index}', layout['free'])
                self.assertEqual(layout['links'][0], [f'h-01/mgmt-p{index}', 'l-01/E1/1'])
                scope.replace(scope.admit())
                assert_physical(self, self.plan, local=True, index=index, outside=self.outside)
                site_id = Site.objects.get(slug='hedgehog').pk
                rows = inventory_rows(self.plan)
                self.assertTrue(_matches_layout(rows, layout, site_id))
                # The stored design is directional. Physical peer membership
                # is symmetric even with every pair and cable order reversed.
                flipped = deepcopy(predicted)
                physical_layout = flipped['rack_local_v1']['layout']
                physical_layout['links'] = [pair[::-1] for pair in reversed(layout['links'])]
                self.assertTrue(_matches_layout(rows, physical_layout, site_id))
                self.assertTrue(self.reader.matches(self.plan.pk, predicted))
                self.assertFalse(self.reader.matches(self.plan.pk, flipped))
                a, b = physical_layout['links'][:2]
                a[0], b[0] = b[0], a[0]
                self.assertFalse(_matches_layout(rows, physical_layout, site_id))
                self.assertEqual(self.current(), predicted)
