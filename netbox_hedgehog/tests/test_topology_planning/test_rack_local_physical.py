"""DIET-827. Independent physical predictions and corrections in #827 comments
8111906449, 8111949802 and 8111967909. No new field is simulated here.
"""
import hashlib
import json
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.test import TestCase
from django.urls import reverse

from dcim.models import Device, Interface, InterfaceTemplate, Rack

from netbox_hedgehog.models.topology_planning import (
    GenerationState, NamingTemplate, PlanServerClass, PlanServerConnection, PlanSwitchClass, SwitchPortZone,
)
from netbox_hedgehog.services.bom_export import get_plan_bom
from netbox_hedgehog.services.device_generator import DeviceGenerator
from netbox_hedgehog.utils.topology_calculations import update_plan_calculations

from .rack_local_fixture import build_legacy_plan
from .test_rack_local_authoring import LOCAL as POLICY, PREFIX, _HiddenInputs, _management
from .test_rack_local_contract import (
    FRONTEND, HOSTS, LOCAL, MGMT_UPLINKS, PhysicalChecks, _export, _inventory_edges, _pair_delta, _pairs,
)
from .test_rack_local_lifecycle import _evidence, _rows, _url


POOLED_SEVEN = LOCAL[:3] + [
    ('h-04/mgmt-p0', 'l-01/E1/4'), ('h-05/mgmt-p0', 'l-02/E1/1'),
    ('h-06/mgmt-p0', 'l-02/E1/2'), ('h-07/mgmt-p0', 'l-02/E1/3'),
]
# Physical host positions from the input-only prediction, independent of the generator.
BOTTOM_U = {
    1: [42, 41, 40, 42, 41, 40, 42],
    13: [30, 17, 4, 30, 17, 4, 30],
    14: [29, 15, 1, 29, 15, 1, 29],
}
# Rack index, host and leaf number, numeric spine port, legacy spine port.
ORDER = [
    (0, 1, 1, 1), (1, 2, 2, 3), (2, 3, 3, 4), (3, 4, 4, 5), (4, 5, 5, 6),
    (5, 6, 6, 7), (6, 7, 7, 8), (7, 8, 8, 9), (8, 9, 9, 10), (9, 10, 10, 2),
]


def _inputs():
    path = Path(__file__).with_name('rack_local_physical_v1.json')
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != '993da567d8fd6610432ae876be4e42904a8c3e3ecfe7c9ddb557b04d69f3974e':
        raise ValueError('Unreviewed physical fixture')
    data = json.loads(raw)
    if hashlib.sha256(path.with_name(data['source']).read_bytes()).hexdigest() != data['source_sha256']:
        raise ValueError('Unreviewed base fixture')
    return data


def _write(obj, **values):
    for name, value in values.items():
        setattr(obj, name, value)
    obj.full_clean()
    obj.save()
    obj.refresh_from_db()


def _switch(plan, key):
    return plan.switch_classes.get(switch_class_id=key)


def _ports(plan, key, kind, numbers):
    zone = _switch(plan, key).port_zones.get(zone_type=kind)
    _write(zone, port_spec=','.join(map(str, numbers)))


def _ordering_draft(plan, inputs):
    server = plan.server_classes.get()
    _write(server, quantity=inputs['hosts'], servers_per_rack=inputs['hosts_per_rack'])
    for category, pattern in inputs['naming'].items():
        _write(plan.naming_templates.get(device_category=category), pattern=pattern)
    _ports(plan, 'l', 'oob', inputs['eligible_oob'])
    # Move the uplink zone off 9/10 before expanding access.
    _ports(plan, 'a', 'uplink', inputs['frontend_uplink_ports'])
    _ports(plan, 'a', 'server', inputs['frontend_server_ports'])
    for key in ('m', 'f'):
        _ports(plan, key, 'fabric', inputs['spine_fabric_ports'])
    for key, numbers in [('a', inputs['frontend_server_ports'] + inputs['frontend_uplink_ports']),
                         ('m', inputs['spine_fabric_ports'])]:
        profile = _switch(plan, key).device_type_extension.device_type
        for number in numbers:
            port, _ = InterfaceTemplate.objects.get_or_create(
                device_type=profile, name=f'E1/{number}', defaults={'type': '100gbase-x-qsfp28'},
            )
            if port.type != '100gbase-x-qsfp28':
                raise ValueError(f'Unexpected native type on {key} E1/{number}')


def _ten_edges(local):
    edges = [('a-1/E1/11', 'f-1/E1/1'), ('a-1/E1/12', 'f-2/E1/1')]
    for _, n, numeric, legacy in ORDER:
        port = numeric if local else legacy
        edges.extend([
            (f'h-{n}/mgmt-p0', f'l-{n}/E1/1'), (f'h-{n}/data-p0', f'a-1/E1/{n}'),
            (f'l-{n}/E1/5', f'm-1/E1/{port}'), (f'l-{n}/E1/6', f'm-2/E1/{port}'),
        ])
    return edges


class RackPhysicalTests(PhysicalChecks, TestCase):
    def setUp(self):
        self.inputs = _inputs()
        self.client.force_login(get_user_model().objects.create_user(
            username='physical-827', is_superuser=True, is_staff=True,
        ))

    def _draft(self, *, local, ordering=False):
        plan = build_legacy_plan(self.inputs['base_case'], omit_management=True)
        if ordering:
            _ordering_draft(plan, self.inputs['ordering'])
        server = plan.server_classes.get()
        url = reverse(PREFIX + 'add') + f'?server_class={server.pk}'
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        hidden = _HiddenInputs(response)
        self.assertEqual(hidden.actions, [''])
        self.assertIn('csrfmiddlewaretoken', hidden.values)
        data = _management(server)
        response = self.client.post(url, {**hidden.values, **data, 'rack_policy': POLICY if local else ''})
        self.assertEqual(response.status_code, 302)
        saved = server.connections.get(connection_id='management')
        self.assertEqual((saved.nic_id, saved.target_zone_id, saved.port_index, saved.port_type),
                         (data['nic'], data['target_zone'], 0, 'ipmi'))
        if local:
            self.assertEqual(getattr(saved, 'rack_policy', None), POLICY,
                             'BLOCKED physical case requires persisted management opt-in')
        else:
            self.assertEqual(getattr(saved, 'rack_policy', ''), '')
        self.assertIsNone(_switch(plan, 'l').override_quantity)
        self.assertEqual(self.inputs['fit']['local_leaf_u'], 1)
        return plan

    def _check_output(self, plan, placements, edges, racks, counts, *, local, height=1):
        result = update_plan_calculations(plan)
        self.assertEqual(result['errors'], [])
        self.assertEqual({name: row['effective'] for name, row in result['summary'].items()}, counts)
        self.assertEqual(result['summary']['l']['calculated'], counts['l'])
        self.assertIsNone(_switch(plan, 'l').override_quantity)
        response = self.client.post(_url(plan, 'generate'))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, plan.get_absolute_url())
        plan.refresh_from_db()
        state = GenerationState.objects.get(plan=plan)
        self.assertEqual((state.status, state.device_count, state.cable_count),
                         ('generated', len(placements), len(edges)))
        self.assertFalse(state.is_dirty())
        management = plan.server_classes.get().connections.get(connection_id='management')
        self.assertEqual(getattr(management, 'rack_policy', ''), POLICY if local else '')
        if local:
            self.assertTrue(state.snapshot.get('rack_local_v1'))
        else:
            self.assertNotIn('rack_local_v1', state.snapshot)
        document, csv_edges = _export(plan)
        self.assert_placements(document, placements)
        self.assert_edges(_inventory_edges(document), edges)
        self.assert_edges(csv_edges, edges)
        self.assert_terminations(plan, edges)
        self.assertEqual(len({end for pair in edges for end in pair}), 2 * len(edges))
        observed = Rack.objects.filter(custom_field_data__hedgehog_plan_id=str(plan.pk))
        self.assertCountEqual(observed.values_list('name', 'u_height', 'starting_unit'),
                              [(name, 42, 1) for name in racks])
        rack_ids = dict(observed.values_list('name', 'pk'))
        devices = Device.objects.filter(custom_field_data__hedgehog_plan_id=str(plan.pk))
        self.assertCountEqual(
            [(name, rack, u, face or None) for name, rack, u, face in
             devices.values_list('name', 'rack_id', 'position', 'face')],
            [(name, rack_ids[rack] if rack else None, u, face) for name, rack, u, face in placements],
        )
        self.assertCountEqual(
            devices.values_list('name', 'device_type__u_height'),
            [(name, height if name.startswith('h-') else 1) for name, *_ in placements],
        )
        self.assertCountEqual(
            [(line.hedgehog_class, line.quantity) for line in get_plan_bom(plan).base_device_items],
            [('h', plan.server_classes.get().quantity), *counts.items()],
        )
        return _pairs(_inventory_edges(document))

    def _ten(self, local):
        plan = self._draft(local=local, ordering=True)
        placements = [(f'h-{n}', f'rack-{i}', 42, 'front') for i, n, *_ in ORDER]
        placements += [(f'l-{n}', f'rack-{i}', 1, 'front') if local else (f'l-{n}', None, None, None)
                       for i, n, *_ in ORDER]
        placements += [(name, None, None, None) for name in ('a-1', 'm-1', 'm-2', 'f-1', 'f-2')]
        observed = self._check_output(plan, placements, _ten_edges(local), [f'rack-{i}' for i in range(10)],
                                      {'l': 10, 'a': 1, 'm': 2, 'f': 2}, local=local)
        self.assertEqual(len(observed), 42)
        self.assertEqual(sum(1 for a, b in observed if 'mgmt-p0' in a or 'mgmt-p0' in b), 10)
        unused = Interface.objects.filter(device__custom_field_data__hedgehog_plan_id=str(plan.pk),
                                          cable__isnull=True)
        self.assertCountEqual(unused.values_list('device__name', 'name', 'type'),
                              [(f'l-{n}', f'E1/{p}', '1000base-t') for n in range(1, 11) for p in (2, 3, 4)] +
                              [(f'f-{n}', f'E1/{p}', '100gbase-x-qsfp28') for n in (1, 2) for p in range(2, 11)])
        self.assertCountEqual(
            plan.locality_ranges.filter(zone__zone_type='oob')
            .values_list('rack_index', 'rack__name', 'server_ordinal_start', 'switch__name', 'logical_sequence'),
            [(i, f'rack-{i}', i, f'l-{n}', ['E1/1']) for i, n, *_ in ORDER],
        )
        return observed

    def test_legacy_ten_leaves_preserve_text_order_on_spines(self):
        observed = self._ten(False)
        missing, extra = _pair_delta(observed, _ten_edges(True))
        self.assertEqual((sum(missing.values()), sum(extra.values())), (18, 18))
        with self.assertRaises(AssertionError):
            self.assert_edges(observed, _ten_edges(True))
        for end in ('m-1', 'm-2'):
            port = 5 if end == 'm-1' else 6
            self.assertIn((f'l-10/E1/{port}', f'{end}/E1/2'), extra)
            self.assertIn((f'l-2/E1/{port}', f'{end}/E1/2'), missing)

    def test_ten_local_leaves_use_numeric_ordinals_on_both_spines(self):
        self._ten(True)

    def _r2(self, plan, hosts, local, height=1):
        racks = ['rack-00', 'rack-01', 'rack-02'] if hosts == 7 else ['rack-00', 'rack-01']
        leaves = ['l-01', 'l-02', 'l-03'] if local and hosts == 7 else ['l-01', 'l-02']
        placements = [(name, HOSTS[name][0], u, 'front')
                      for name, u in zip(list(HOSTS)[:hosts], BOTTOM_U[height][:hosts], strict=True)]
        placements += [(leaf, racks[i], 1, 'front') if local else (leaf, None, None, None)
                       for i, leaf in enumerate(leaves)]
        placements += [(name, None, None, None) for name in ('a-01', 'm-01', 'm-02', 'f-01', 'f-02')]
        access = LOCAL[:hosts] if local or hosts == 6 else POOLED_SEVEN
        edges = access + FRONTEND[:hosts] + FRONTEND[-2:] + MGMT_UPLINKS[:2 * len(leaves)]
        actual = self._check_output(plan, placements, edges, racks, {'l': len(leaves), 'a': 1, 'm': 2, 'f': 2},
                                    local=local, height=height)
        if local or hosts == 6:
            expected = [(0, 'rack-00', 'l-01', 0, 2, [1, 2, 3]), (1, 'rack-01', 'l-02', 3, 5, [1, 2, 3])]
            if hosts == 7:
                expected.append((2, 'rack-02', 'l-03', 6, 6, [1]))
        else:
            expected = [(0, 'rack-00', 'l-01', 0, 2, [1, 2, 3]), (1, 'rack-01', 'l-01', 3, 3, [4]),
                        (1, 'rack-01', 'l-02', 4, 5, [1, 2]), (2, 'rack-02', 'l-02', 6, 6, [3])]
        self.assertCountEqual(
            plan.locality_ranges.filter(zone__zone_type='server').values_list(
                'rack_index', 'rack__name', 'switch__name', 'physical_sequence',
            ), [(0, 'rack-00', 'a-01', [1, 2, 3]), (1, 'rack-01', 'a-01', [4, 5, 6])] +
            ([(2, 'rack-02', 'a-01', [7])] if hosts == 7 else []),
        )
        self.assertCountEqual(
            plan.locality_ranges.filter(zone__zone_type='oob').values_list(
                'rack_index', 'rack__name', 'switch__name', 'server_ordinal_start',
                'server_ordinal_end', 'physical_sequence',
            ), expected,
        )
        return actual

    def _resize(self, local):
        plan = self._draft(local=local)
        server = plan.server_classes.get()
        edit = reverse('plugins:netbox_hedgehog:planserverclass_edit', args=[server.pk])
        history = []
        for n in self.inputs['resize']['host_counts']:
            if history:
                page = self.client.get(edit)
                self.assertEqual(page.status_code, 200)
                hidden = _HiddenInputs(page)
                self.assertEqual(hidden.actions, [''])
                response = self.client.post(edit, {
                    **hidden.values, 'plan': plan.pk, 'server_class_id': 'h', 'quantity': n,
                    'server_device_type': server.server_device_type_id, 'gpus_per_server': 0,
                    'place_in_racks': True, 'servers_per_rack': 3,
                })
                self.assertEqual(response.status_code, 302)
                server.refresh_from_db()
                self.assertEqual((server.plan_id, server.quantity, server.servers_per_rack), (plan.pk, n, 3))
                self.assertEqual(getattr(server.connections.get(connection_id='management'), 'rack_policy', ''),
                                 POLICY if local else '')
            history.append(self._r2(plan, n, local))
            if n == 6:
                for name, port in [('m-01', 'E1/3'), ('m-02', 'E1/3'), ('a-01', 'E1/7')]:
                    self.assertIsNone(Interface.objects.get(
                        device__custom_field_data__hedgehog_plan_id=str(plan.pk), device__name=name, name=port,
                    ).cable_id)
        start, smaller, restored = history
        self.assertEqual(start, restored)
        if local:
            self.assertEqual(set(start) - set(smaller), set(_pairs([LOCAL[-1], FRONTEND[6], *MGMT_UPLINKS[-2:]])))
            self.assertTrue(set(smaller).issubset(start))
        else:
            self.assertIn(('h-04/mgmt-p0', 'l-01/E1/4'), start)
            self.assertIn(('h-04/mgmt-p0', 'l-02/E1/1'), smaller)

    def test_legacy_resize_moves_fourth_host_and_restores_original(self):
        self._resize(False)

    def test_local_resize_keeps_first_six_hosts_and_removes_only_last_rack(self):
        self._resize(True)

    def _height(self, plan, height):
        self.assertIn(height, self.inputs['fit']['host_heights_u'])
        _write(plan.server_classes.get().server_device_type, u_height=height)

    def test_legacy_fourteen_u_fills_u1_without_a_leaf(self):
        plan = self._draft(local=False)
        self._height(plan, 14)
        self._r2(plan, 7, False, 14)

    def test_legacy_thirteen_u_has_space_below_hosts(self):
        plan = self._draft(local=False)
        self._height(plan, 13)
        self._r2(plan, 7, False, 13)

    def test_legacy_fifteen_u_refused_with_existing_capacity_diagnostic(self):
        plan = self._draft(local=False)
        self._height(plan, 15)
        self.assertEqual(update_plan_calculations(plan)['errors'], [])
        generator = DeviceGenerator(plan)
        before = _evidence()
        with self.assertRaisesRegex(ValidationError, r'Rack capacity exceeded: 3 servers x 15(?:\.0+)?U > 42U'):
            generator.generate_all()
        self.assertEqual(_evidence(), before)

    def test_local_thirteen_u_has_room_for_u1_leaf(self):
        plan = self._draft(local=True)
        self._height(plan, 13)
        self._r2(plan, 7, True, 13)

    def _change(self, plan, case):
        """Represent later catalog/draft drift, including edits the UI may reject.

        Read back the exact row. Do not depend on bypassing model validation
        for the *original* plan or the operator's opt-in.
        """
        change = self.inputs['individual_changes_after_valid_opt_in'][case]
        if case in ('wrong_access_medium', 'missing_access_template', 'wrong_nic_medium'):
            if 'nic' in change:
                module = plan.server_classes.get().nics.get(nic_id=change['nic']).module_type
                templates = InterfaceTemplate.objects.filter(module_type=module)
            else:
                device = _switch(plan, change['switch']).device_type_extension.device_type
                templates = InterfaceTemplate.objects.filter(device_type=device)
            target = templates.get(name=change['port'])
            self.assertEqual(target.type, '1000base-t')
            if case == 'missing_access_template':
                fields = {'name': change['rename_to']}
            else:
                fields = {'type': change['type']}
        elif case == 'short_spine':
            target = _switch(plan, change['switch']).port_zones.get(zone_type='fabric')
            fields = {'port_spec': ','.join(map(str, change['fabric_ports']))}
        elif case in ('duplicate_rack', 'duplicate_leaf'):
            category = case.removeprefix('duplicate_')
            target = plan.naming_templates.get(device_category=category)
            fields = {'pattern': change[category + '_pattern']}
        elif case == 'equal_override':
            target = _switch(plan, change['switch'])
            fields = {'override_quantity': change['quantity']}
        elif case == 'membership_only':
            target = plan.server_classes.get()
            fields = {'membership_only': change}
        else:
            self.fail(f'Unknown drift case {case}')
        for key, value in fields.items():
            self.assertNotEqual(getattr(target, key), value)
        self.assertEqual(type(target).objects.filter(pk=target.pk).update(**fields), 1)
        target.refresh_from_db()
        self.assertEqual({k: getattr(target, k) for k in fields}, fields)
        plan.refresh_from_db()

    def test_legacy_each_input_change_is_real_and_isolated(self):
        plan = self._draft(local=False)

        def inputs():
            return _rows(InterfaceTemplate, PlanServerClass, NamingTemplate, SwitchPortZone,
                         PlanSwitchClass)

        baseline = inputs()
        for case in self.inputs['individual_changes_after_valid_opt_in']:
            with self.subTest(case=case):
                with transaction.atomic():
                    self._change(plan, case)
                    self.assertNotEqual(inputs(), baseline)
                    transaction.set_rollback(True)
                self.assertEqual(inputs(), baseline)
        plan.refresh_from_db()
        self.assertIsNone(_switch(plan, 'l').override_quantity)
        self.assertFalse(plan.server_classes.get().membership_only)
        self.assertEqual(update_plan_calculations(plan)['errors'], [])

    def _refusal(self, plan, code, detail, racks=None):
        before = _evidence()
        source = _rows(InterfaceTemplate, PlanServerClass, PlanServerConnection, NamingTemplate, SwitchPortZone)
        result = update_plan_calculations(plan)
        self.assertEqual(_evidence(), before)
        self.assertEqual(_rows(InterfaceTemplate, PlanServerClass, PlanServerConnection,
                               NamingTemplate, SwitchPortZone), source)
        self.assertEqual(result['summary'], {})
        self.assertTrue(result['errors'])
        self.assertEqual({e.get('code') for e in result['errors']}, {code})
        for error in result['errors']:
            self.assertRegex(error['error'], detail)
        if racks is not None:
            self.assertCountEqual([e.get('rack') for e in result['errors']], racks)

    def _drift(self, case, code, detail, racks=None):
        plan = self._draft(local=True)
        self._r2(plan, 7, True)
        self._change(plan, case)
        self._refusal(plan, code, detail, racks)

    def test_local_fourteen_u_overlaps_leaf_only_in_full_racks(self):
        plan = self._draft(local=True)
        self._height(plan, 14)
        self._refusal(plan, 'rack_local_space', r'(?i)\bU\s*1\b', ['rack-00', 'rack-01'])

    def test_local_fifteen_u_exceeds_configured_height(self):
        plan = self._draft(local=True)
        self._height(plan, 15)
        self._refusal(plan, 'rack_local_space', r'42\s*U')

    def test_wrong_access_type_names_the_two_affected_racks(self):
        self._drift('wrong_access_medium', 'rack_local_port', r'\bE1/2\b', ['rack-00', 'rack-01'])

    def test_missing_template_cannot_be_fabricated_or_bypassed(self):
        self._drift('missing_access_template', 'rack_local_port', r'\bE1/2\b', ['rack-00', 'rack-01'])

    def test_wrong_management_nic_type_affects_all_racks(self):
        self._drift('wrong_nic_medium', 'rack_local_port', 'mgmt.*p0', ['rack-00', 'rack-01', 'rack-02'])

    def test_short_management_spines_cannot_pool_or_add_switches(self):
        self._drift('short_spine', 'rack_local_spine', r'(?i)management')

    def test_duplicate_rack_name_cannot_merge_racks(self):
        self._drift('duplicate_rack', 'rack_local_conflict', 'rack-fixed')

    def test_duplicate_leaf_name_cannot_merge_switches(self):
        self._drift('duplicate_leaf', 'rack_local_conflict', 'l-fixed')

    def test_equal_override_is_still_a_competing_quantity(self):
        self._drift('equal_override', 'rack_local_conflict', r'(?i)override')

    def test_membership_alone_cannot_prove_fit(self):
        self._drift('membership_only', 'rack_local_unsupported', r'(?i)membership|position')
