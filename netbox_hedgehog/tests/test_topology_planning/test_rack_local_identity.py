"""DIET-827, identity and replay. See decisions 8109524527 and 8114328561.

Observe real Generate requests and the captured handler, not broker delivery.
The two-port variant adds a native copper p1 before either generation.
"""
from collections import Counter
from copy import deepcopy

from django.test import TestCase

from dcim.models import Device, Interface, InterfaceTemplate, Rack, Site

from netbox_hedgehog.models.topology_planning import GenerationState
from netbox_hedgehog.services.device_generator import DeviceGenerator
from netbox_hedgehog.utils.snapshot_builder import build_plan_snapshot

from . import test_rack_local_lifecycle as lifecycle
from .test_rack_local_contract import (
    FRONTEND, HOSTS, LEGACY, LEGACY_PLACEMENTS, LOCAL, MGMT_UPLINKS,
    _export, _inventory_edges, _pair_delta, _pairs,
)
from .test_rack_local_lifecycle import _inventory, _url
from .test_rack_local_safety import SafetyChecks, _observe, _result


LOCAL_POSITIONS = [
    (name, rack, u, 'front') for name, (rack, u, *_) in HOSTS.items()
] + [
    ('l-01', 'rack-00', 1, 'front'), ('l-02', 'rack-01', 1, 'front'),
    ('l-03', 'rack-02', 1, 'front'),
] + [(name, None, None, None) for name in ('a-01', 'm-01', 'm-02', 'f-01', 'f-02')]


class RackIdentityTests(SafetyChecks, TestCase):
    setUp = lifecycle.RackLocalLifecycleTests.setUp
    _plan = lifecycle.RackLocalLifecycleTests._plan

    def _prepare(self, local, *, two_ports=False):
        self.plan = plan = self._plan('R2', local=local)
        self.management = plan.server_classes.get().connections.get(connection_id='management')
        if two_ports:
            module = self.management.nic.module_type
            InterfaceTemplate.objects.create(module_type=module, name='p1', type='1000base-t')
            self.assertCountEqual(InterfaceTemplate.objects.filter(module_type=module).values_list('name', 'type'),
                                  [('p0', '1000base-t'), ('p1', '1000base-t')])
        if not local:
            leaf = plan.switch_classes.get(switch_class_id='l')
            leaf.override_quantity = 3
            leaf.save()
        self._calculate(plan, 3 if local else 2)
        self.edges = (LOCAL if local else LEGACY) + MGMT_UPLINKS + FRONTEND
        self.positions = LOCAL_POSITIONS if local else LEGACY_PLACEMENTS
        return self._sync(plan, self.edges)

    def _identity(self, state, *, local):
        plan = self.plan
        self.assertEqual(state.sync_display_state(), 'in_sync')
        self.assertEqual(bool(state.snapshot.get('rack_local_v1')), local)
        document, csv_edges = _export(plan)
        self.assert_placements(document, self.positions)
        self.assert_edges(_inventory_edges(document), self.edges)
        self.assert_edges(csv_edges, self.edges)
        self.assert_terminations(plan, self.edges)
        scope = {'custom_field_data__hedgehog_plan_id': str(plan.pk)}
        site = Site.objects.get(slug=DeviceGenerator.DEFAULT_SITE_SLUG)
        self.assertCountEqual(Device.objects.filter(**scope).values_list(
            'name', 'rack__name', 'position', 'face', 'site_id',
        ), [(*row, site.pk) for row in self.positions])
        self.assertCountEqual(Rack.objects.filter(**scope).values_list('name', 'site_id'),
                              [(name, site.pk) for name in ('rack-00', 'rack-01', 'rack-02')])
        free = Interface.objects.filter(device__in=Device.objects.filter(**scope), cable__isnull=True)
        free_access = [('l-01', 'E1/4'), ('l-02', 'E1/4'), ('l-03', 'E1/4'), ('l-03', 'E1/3')]
        free_access.append(('l-03', 'E1/2') if local else ('l-02', 'E1/3'))
        self.assertCountEqual(free.values_list('device__name', 'name'), free_access + [
            ('a-01', 'E1/8'), ('m-01', 'E1/4'), ('m-02', 'E1/4'),
            *((spine, f'E1/{i}') for spine in ('f-01', 'f-02') for i in (2, 3, 4)),
        ])
        cells = list(plan.locality_ranges.order_by('rack_index', 'switch__name', 'zone__zone_name').values(
            'server_class__server_class_id', 'rack__name', 'switch__name', 'zone__zone_name',
            'rack_index', 'distribution', 'alloc_seq_start', 'alloc_seq_end', 'server_ordinal_start',
            'server_ordinal_end', 'logical_sequence', 'physical_sequence', 'port_count', 'spans_boundary',
        ))
        self.assertTrue(cells)
        if local:
            self.assertEqual([(row['rack__name'], row['switch__name'], row['physical_sequence'])
                              for row in cells if row['zone__zone_name'] == 'oob'], [
                ('rack-00', 'l-01', [1, 2, 3]), ('rack-01', 'l-02', [1, 2, 3]),
                ('rack-02', 'l-03', [1]),
            ])
        return _result(state), cells

    def _repeat(self, local):
        first = self._identity(self._prepare(local), local=local)
        with _observe('generate_all') as generate:
            second = self._sync(self.plan, self.edges)
        generate.assert_called_once()
        self.assertEqual(self._identity(second, local=local), first)

    def test_legacy_repeat_generation(self):
        self._repeat(False)

    def test_local_repeat_generation(self):
        self._repeat(True)

    def test_export_comparator_distinguishes_missing_extra_and_swaps(self):
        self._prepare(False)
        document, _ = _export(self.plan)
        edges = _pairs(_inventory_edges(document))
        self.assert_edges([(b, a) for a, b in edges], self.edges)
        for a, b, c, d in [
            ('h-01/mgmt-p0', 'l-01/E1/1', 'h-02/mgmt-p0', 'l-01/E1/2'),
            ('a-01/E1/2', 'h-02/data-p0', 'a-01/E1/5', 'h-05/data-p0'),
            ('l-02/E1/5', 'm-01/E1/2', 'l-02/E1/6', 'm-02/E1/2'),
        ]:
            with self.subTest(a=a):
                wrong = edges.copy()
                wrong.remove((a, b))
                wrong.remove((c, d))
                wrong.extend([(a, d), (c, b)])
                self.assertEqual(Counter(end for pair in wrong for end in pair),
                                 Counter(end for pair in edges for end in pair))
                self.assertEqual(_pair_delta(wrong, self.edges),
                                 (Counter([(a, b), (c, d)]), Counter([(a, d), (c, b)])))
                with self.assertRaises(AssertionError):
                    self.assert_edges(wrong, self.edges)
        extra = ('a-01/E1/8', 'f-02/E1/4')
        for wrong, missing, added in [(edges[1:], [edges[0]], []), (edges + [extra], [], [extra])]:
            self.assertEqual(_pair_delta(wrong, self.edges), (Counter(missing), Counter(added)))
            with self.assertRaises(AssertionError):
                self.assert_edges(wrong, self.edges)

    def test_placement_comparator_detects_leaf_membership_only(self):
        # Challenge the document reader without pretending to generate local inventory.
        self._prepare(False)
        document, _ = _export(self.plan)
        self.assert_placements(document, LEGACY_PLACEMENTS)
        leaves = {d['name']: d for d in document['devices'] if d['name'].startswith('l-')}
        for name, rack, u, face in LOCAL_POSITIONS:
            if name in leaves:
                leaves[name].update(rack=rack, position=u, face=face)
        self.assert_placements(document, LOCAL_POSITIONS)
        original = deepcopy(document['cables'])
        leaves['l-01']['rack'], leaves['l-02']['rack'] = 'rack-01', 'rack-00'
        self.assertEqual(document['cables'], original)
        with self.assertRaisesRegex(AssertionError, 'l-01'):
            self.assert_placements(document, LOCAL_POSITIONS)

    def _index_only(self, local):
        accepted = self._prepare(local, two_ports=True)
        initial = _inventory()
        row = self.management
        query = type(row).objects.filter(pk=row.pk)
        before = query.values().get()
        self.assertEqual(before['port_index'], 0)
        self.assertEqual(query.update(port_index=1), 1)
        self.assertEqual(query.values().get(), {**before, 'port_index': 1})
        query.get().full_clean()
        state = GenerationState.objects.get(plan=self.plan)
        current = build_plan_snapshot(state.plan)
        if local:
            self.assertTrue(current['rack_local_v1'])
            self.assertNotEqual(current['rack_local_v1'], accepted.snapshot['rack_local_v1'])
            self.assertTrue(state.is_dirty())
            self.assertNotEqual(state.sync_display_state(), 'in_sync')
        else:
            self.assertEqual(current, accepted.snapshot)
        self.assertEqual(_inventory(), initial)
        self.assertEqual(_result(GenerationState.objects.get(plan=self.plan)), _result(accepted))
        expected = [(a.replace('mgmt-p0', 'mgmt-p1'), b) for a, b in self.edges]
        response = self.client.post(_url(self.plan, 'generate'))
        self.assertRedirects(response, self.plan.get_absolute_url(), fetch_redirect_response=False)
        # The generator can replace the GenerationState row during cleanup.
        state = GenerationState.objects.get(plan=self.plan)
        self.assertEqual((state.status, state.device_count, state.cable_count), ('generated', 15, 22))
        self.assertEqual(state.sync_display_state(), 'in_sync')
        if local:
            self.assertEqual(state.snapshot['rack_local_v1'], current['rack_local_v1'])
        document, csv_edges = _export(self.plan)
        self.assert_edges(_inventory_edges(document), expected)
        self.assert_edges(csv_edges, expected)
        self.assert_placements(document, self.positions)
        ports = Interface.objects.filter(device__custom_field_data__hedgehog_plan_id=str(self.plan.pk),
                                         name__in=['mgmt-p0', 'mgmt-p1'])
        port_rows = ports.values_list('device__name', 'name', 'module__module_bay__name',
                                      'module__module_type__model', 'type', 'cable_id')
        self.assertCountEqual([(*facts, cable is None) for *facts, cable in port_rows],
                              [(host, name, 'mgmt', 'mgmt-827', '1000base-t', name == 'mgmt-p0')
                               for host in HOSTS for name in ('mgmt-p0', 'mgmt-p1')])
        attached = Interface.objects.filter(
            device__custom_field_data__hedgehog_plan_id=str(self.plan.pk), cable__isnull=False,
        ).values_list('cable_id', 'device__name', 'name')
        by_cable = {}
        for cable_id, host, port in attached:
            by_cable.setdefault(cable_id, []).append(f'{host}/{port}')
        self.assert_edges(by_cable.values(), expected)
        self.assertEqual(query.update(port_index=0), 1)
        self.assertEqual(query.values().get(), before)
        self.assertEqual(_result(self._sync(self.plan, self.edges)), _result(accepted))

    def test_legacy_index_change_is_real_despite_snapshot_omission(self):
        self._index_only(False)

    def test_local_index_change_invalidates_and_rewires_only_management(self):
        self._index_only(True)

    def _site_drift(self, local):
        accepted = self._prepare(local)
        site = Site.objects.get(slug=DeviceGenerator.DEFAULT_SITE_SLUG)
        other = Site.objects.create(name='Replacement-827', slug='replacement-827')
        if local:
            original = self._identity(accepted, local=True)
        dispatch = self._enqueue(self.plan)
        self.assertEqual(Site.objects.filter(pk=site.pk).update(slug='original-827'), 1)
        self.assertEqual(Site.objects.filter(pk=other.pk).update(slug=site.slug), 1)
        self.assertEqual(Site.objects.get(slug=DeviceGenerator.DEFAULT_SITE_SLUG), other)
        self.assertEqual(self._owned_racks().filter(site=site).count(), 3)
        if not local:
            # Establish that this mutation really redirects the shipped site resolver.
            self.assertEqual(DeviceGenerator(plan=self.plan).site, other)
            return
        before = self._preserved()
        with _observe('_cleanup_generated_objects') as cleanup:
            job = self._run_fresh(dispatch)
        cleanup.assert_not_called()
        self.assertIn(job.status, ('failed', 'errored'))
        self.assertIn('rack_local_stale', str(job.error) + str(job.log_entries))
        state = GenerationState.objects.get(plan=self.plan)
        self.assertEqual((state.job_id, state.status), (job.pk, 'failed'))
        self.assertEqual(_result(state), _result(accepted))
        self.assertEqual(self._preserved(), before)

        # Reopen only the original destination, then exercise a new admitted job.
        self.assertEqual(Site.objects.filter(pk=other.pk).update(slug=other.slug), 1)
        self.assertEqual(Site.objects.filter(pk=site.pk).update(slug=site.slug), 1)
        self.assertEqual(Site.objects.get(slug=DeviceGenerator.DEFAULT_SITE_SLUG), site)
        retry = self._enqueue(self.plan)
        self.assertNotEqual(retry.keywords['job'].pk, job.pk)
        completed = self._run_fresh(retry)
        self.assertEqual(completed.status, 'completed', completed.error)
        restored = GenerationState.objects.get(plan=self.plan)
        self.assertEqual((restored.status, restored.job_id), ('generated', completed.pk))
        self.assertEqual(self._identity(restored, local=True), original)

    def test_legacy_site_rebinding_changes_resolved_target(self):
        self._site_drift(False)

    def test_local_queued_site_rebinding_refused_before_cleanup(self):
        self._site_drift(True)
