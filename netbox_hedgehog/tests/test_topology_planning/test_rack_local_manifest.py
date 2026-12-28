"""#827 private consistency only. The physical proof and all receipts roll back."""
from copy import deepcopy
from datetime import timedelta
from hashlib import sha256
from importlib import import_module
import json
from unittest.mock import patch
from uuid import uuid4

from django.db import IntegrityError, transaction
from django.test import TestCase
from django.utils import timezone

from dcim.models import Cable, CablePath, CableTermination, Device, Interface, Module, ModuleBay, Rack, Site
from netbox_hedgehog.models.topology_planning import GenerationState, PlanLocalityRange, RackAcceptance, RackAttempt
from netbox_hedgehog.services.rack_policy import pooled_blocker
from netbox_hedgehog.services.rack_transaction import proof
from netbox_hedgehog.utils.snapshot_builder import build_plan_snapshot

from .rack_local_fixture import read_input
from .test_rack_local_boundaries import _observe_writes
from .test_rack_local_contract import FRONTEND, LEGACY, LOCAL, MGMT_UPLINKS
from .test_rack_local_identity import LOCAL_POSITIONS
from .test_rack_local_physical import POOLED_SEVEN
from .test_rack_local_transaction import INTRUSIONS, ScenarioInputs, _intrusion, _isolated_edit, _observe_effects
from .test_rack_local_transaction_inventory import assert_physical, ordinary


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _expected(plan, local):
    # Fixed source predictions, independent of resolver, receipt and installed ports.
    leaves = 3 if local else 2
    edges = (LOCAL if local else POOLED_SEVEN) + MGMT_UPLINKS[:2 * leaves] + FRONTEND
    mounts = LOCAL_POSITIONS if local else [
        (name, rack, u, face) if name.startswith('h-') else (name, None, None, None)
        for name, rack, u, face in LOCAL_POSITIONS if name != 'l-03'
    ]
    free = ['a-01/E1/8', *(f'f-0{i}/E1/{j}' for i in (1, 2) for j in (2, 3, 4))]
    free += [f'm-0{i}/E1/{j}' for i in (1, 2) for j in range(leaves + 1, 5)]
    free += ['l-02/E1/4']
    if local:
        free += ['l-01/E1/4', 'l-03/E1/2', 'l-03/E1/3', 'l-03/E1/4']
    # Independently enumerate native media from the pinned input before any
    # devices exist. Card type IDs come from the design, never the installed NIC.
    source = read_input()
    cards = dict(plan.server_classes.get().nics.values_list('nic_id', 'module_type_id'))
    ports = {}
    for name, *_ in mounts:
        if name.startswith('h-'):
            for spec in source['connections'].values():
                slot = spec['nic']
                medium = source['interfaces'][str(spec['gbps'])]['type']
                ports[f"{name}/{slot}-{spec['template']}"] = [medium, slot, cards[slot]]
        else:
            for zone in source['switches'][name[0]]['zones'].values():
                medium = source['interfaces'][str(zone['gbps'])]['type']
                for number in zone['ports']:
                    ports[f'{name}/E1/{number}'] = [medium, None, None]
    return dict(version=1, mounts=list(map(list, mounts)), links=list(map(list, edges)), free=free, ports=ports)


class ManifestTests(ScenarioInputs, TestCase):
    def test_comparison(self):
        self.prepare()
        expected = _expected(self.plan, True)
        with proof(plan_id=self.plan.pk, actor_id=self.user.pk) as scope:
            scope.replace(scope.admit())
            assert_physical(self, self.plan, local=True, outside=self.outside)
            try:
                reader = import_module('netbox_hedgehog.services._rack_manifest')
            except ModuleNotFoundError as exc:
                if exc.name != 'netbox_hedgehog.services._rack_manifest':
                    raise
                self.fail('Missing private comparison. No receipt comparisons executed.')
            self.exercise(reader, expected, local=True)

    def test_pooled_control(self):
        self.prepare(pooled=True)
        expected = _expected(self.plan, False)
        with proof(plan_id=self.plan.pk, actor_id=self.user.pk) as scope:
            with scope.witness_pooled():
                ordinary(self, self.plan)
            assert_physical(self, self.plan, local=False, outside=self.outside)
            self.exercise(import_module('netbox_hedgehog.services._rack_manifest'), expected, local=False)

    def exercise(self, reader, expected, *, local):
        site = Site.objects.get(slug='hedgehog')
        mode = 'local' if local else 'pooled'
        counts = (15, 30, 22) if local else (14, 26, 20)
        reference = dict(plan_id=self.plan.pk, site_id=site.pk, actor_id=self.user.pk, mode=mode,
                         generation_id=uuid4(), attempt_id=uuid4(), request_id=uuid4(), layout=expected)
        with _observe_writes() as writes:
            inventory = reader.observe(self.plan.pk)
        self.assertEqual(writes, [])
        self.assertEqual(len(inventory['interfaces']), 58 if local else 52)
        self.assertEqual(len(inventory['ends']), 2 * counts[2])
        self.assertEqual(len(inventory['paths']), 2 * counts[2])
        self.assertEqual(len(inventory['racks']), 3)
        groups = dict(devices=Device, racks=Rack, interfaces=Interface, cables=Cable, paths=CablePath,
                      ends=CableTermination, bays=ModuleBay, modules=Module, locality=PlanLocalityRange,
                      tags=Device.tags.through)
        self.assertEqual(set(inventory), {'version', *groups})
        for key, model in groups.items():
            with self.subTest(group=key):
                self.assertEqual([r['id'] for r in inventory[key]], sorted(model.objects.values_list('pk', flat=True)))
                for row in inventory[key]:
                    self.assertEqual(set(row), {'id', 'digest'})
                    self.assertRegex(row['digest'], r'^[a-f0-9]{64}$')
        # Keep the creation reference outside the saved records.
        reference['inventory_digest'] = _digest(inventory)
        snapshot = build_plan_snapshot(self.plan)
        if local:
            snapshot.pop('rack_policy_drafts')
            snapshot['rack_local_v1'] = deepcopy(expected)
        reference['snapshot_digest'] = _digest(snapshot)

        def compare(reason, *, physical=None, **changes):
            with _observe_writes() as attempts, _observe_effects(self) as callbacks:
                with patch.object(reader, '_matches_layout', wraps=reader._matches_layout) as checked:
                    result = reader.compare(**{**reference, **changes})
            if physical is not None:
                self.assertEqual(checked.call_count, int(physical))
            self.assertEqual(attempts, [])
            callbacks.assert_not_called()
            self.assertEqual(result, reason)

        if local:
            GenerationState.objects.create(plan=self.plan, device_count=counts[0], interface_count=counts[1],
                                           cable_count=counts[2], snapshot=snapshot)
        state = GenerationState.objects.get(plan=self.plan)
        reference.update(state_id=state.pk, accepted_at=state.generated_at)
        compare('unverified')
        with _isolated_edit():
            # Partial rows cannot promote a result. No real first success is written.
            self.seed(reference, site, state, counts, inventory, omit_receipt=True)
            compare('unverified')
        for key, bad in [('site_id', site.pk + 1), ('site_slug', 'copied'), ('mode', 'pooled' if local else 'local'),
                         ('accepted_at', timezone.now() - timedelta(days=1)), ('interface_count', 58),
                         ('snapshot_digest', '0' * 64), ('generation_id', uuid4())]:
            with self.subTest(receipt=key), _isolated_edit():
                self.seed(reference, site, state, counts, inventory, receipt={key: bad})
                compare('unverified')
        for key, bad in [('status', 'failed'), ('actor_id', self.editor.pk), ('request_id', uuid4()),
                         ('plan', self.other), ('base_generation_id', uuid4()), ('destination', {'id': True}),
                         ('ownership', {'empty': 1}), ('design', {'version': 1}), ('mode', 'pooled' if local else 'local')]:
            with self.subTest(attempt=key), _isolated_edit():
                self.seed(reference, site, state, counts, inventory, attempt={key: bad})
                compare('unverified')
        for version in (True, 2):
            with self.subTest(sql_version=version):
                with self.assertRaises(IntegrityError) as caught, transaction.atomic():
                    self.seed(reference, site, state, counts, {**inventory, 'version': version})
                self.assertEqual(caught.exception.__cause__.diag.constraint_name, 'rack_receipt_shape')
        for key, bad in [('devices', [None]), ('unknown', []), ('version', 1.0),
                         ('ends', inventory['ends'][:-1]), ('devices', inventory['devices'][::-1]),
                         ('interfaces', [*inventory['interfaces'], inventory['interfaces'][0]])]:
            with self.subTest(manifest=key), _isolated_edit():
                changed = {**inventory, key: bad}
                self.seed(reference, site, state, counts, changed)
                # Even when the caller's digest agrees with malformed data.
                compare('unverified', inventory_digest=_digest(changed))

        cases = ['swap', 'bad mount', 'missing spare', 'boolean', 'duplicate', 'wrong spare type']
        if local:
            cases.append('wrong pairs')
        for case in cases:
            with self.subTest(colluding_inputs=case), _isolated_edit():
                wrong = deepcopy(expected)
                if case == 'wrong pairs':
                    wrong['links'][:7] = list(map(list, LEGACY))
                    wrong['free'][wrong['free'].index('l-03/E1/2')] = 'l-02/E1/3'
                elif case == 'swap':
                    first, second = wrong['links'][:2]
                    first[1], second[1] = second[1], first[1]
                elif case == 'bad mount':
                    wrong['mounts'][0][1] = 'rack-01'
                elif case == 'missing spare':
                    wrong['free'].pop()
                elif case == 'wrong spare type':
                    wrong['ports']['a-01/E1/8'][0] = '1000base-t'
                elif case == 'boolean':
                    wrong['version'] = True
                else:
                    wrong['links'][0] = wrong['links'][1]
                projection = {**snapshot, 'rack_local_v1': wrong} if local else snapshot
                self.assertEqual(GenerationState.objects.filter(pk=state.pk).update(snapshot=projection), 1)
                changed = dict(layout=wrong, snapshot_digest=_digest(projection))
                self.seed({**reference, **changed}, site, state, counts, inventory)
                compare('unverified', physical=True, **changed)

        # A replacement baseline cannot excuse a wrong installed port.
        for case, fields in [('medium', {'type': '1000base-t'}), ('disabled', {'enabled': False}),
                             ('lane', {'custom_field_data': {'hedgehog_breakout_index': 0}}),
                             ('manual speed', {'speed': 1000}), ('wrong NIC', None), ('swap cards', None)]:
            with self.subTest(reobserved=case), _isolated_edit():
                if fields is None:
                    port = Interface.objects.get(device__name='h-01', name='mgmt-p0')
                    data = Interface.objects.get(device_id=port.device_id, name='data-p0')
                    self.assertNotEqual(port.module_id, data.module_id)
                    if case == 'swap cards':
                        self.assertEqual(Interface.objects.filter(pk=data.pk).update(module_id=port.module_id), 1)
                    fields = {'module_id': data.module_id}
                else:
                    port = Interface.objects.get(device__name='a-01', name='E1/8')
                    self.assertIsNone(port.cable_id)
                self.assertEqual(Interface.objects.filter(pk=port.pk).update(**fields), 1)
                reobserved = reader.observe(self.plan.pk)
                self.assertNotEqual(reobserved, inventory)
                self.seed(reference, site, state, counts, reobserved)
                compare('unverified', physical=True, inventory_digest=_digest(reobserved))
        with _isolated_edit():
            # Exchange two port names in one rack. Even a newly fingerprinted
            # record of this graph disagrees with the predicted cable pairs.
            ports = Interface.objects.filter(device__name='l-01')
            first, second = (ports.get(name=f'E1/{n}').pk for n in (1, 2))
            for pk, name in ((first, 'temporary'), (second, 'E1/1'), (first, 'E1/2')):
                self.assertEqual(ports.filter(pk=pk).update(name=name), 1)
            wrong = reader.observe(self.plan.pk)
            self.assertNotEqual(wrong, inventory)
            self.seed(reference, site, state, counts, wrong)
            compare('unverified', physical=True, inventory_digest=_digest(wrong))
        saved = self.seed(reference, site, state, counts, inventory)
        saved.refresh_from_db()
        self.assertEqual(saved.rack_generation_id, reference['generation_id'])
        compare('consistent', physical=True)
        for value in (float('nan'), tuple(expected['links']), {0: None, 'a': 1}):
            compare('unverified', physical=False, layout={**expected, 'links': value})
        self.assertIn('rack-local evidence', pooled_blocker(self.plan))
        self.assertIsNone(self.plan.last_generated_at)
        self.assertEqual(saved.sync_display_state(), 'snapshot_incomplete')
        for key, bad in [('generation_id', uuid4()), ('attempt_id', uuid4()), ('site_id', True),
                         ('plan_id', self.other.pk), ('accepted_at', None), ('state_id', state.pk + 1), ('snapshot_digest', '0' * 64),
                         ('inventory_digest', '1' * 64)]:
            with self.subTest(reference=key):
                compare('unverified', **{key: bad})
        for key, bad in [('snapshot', {}), ('status', 'failed'), ('rack_generation_id', None),
                         ('device_count', 40), ('mismatch_report', [{}])]:
            with self.subTest(state=key), _isolated_edit():
                self.assertEqual(GenerationState.objects.filter(pk=saved.pk).update(**{key: bad}), 1)
                compare('unverified')
        with _isolated_edit():
            from .test_rack_local_storage import _decision
            _decision(self.plan)
            compare('unverified')
        with _isolated_edit():
            Site.objects.filter(pk=site.pk).update(slug='moved')
            compare('unverified')
        # Binding check only. The retained ordered design disagrees before
        # physical inspection. A physical cable itself has no list ordinal.
        for key in ('links', 'mounts', 'free'):
            with self.subTest(binding_order=key):
                broken = deepcopy(expected)
                broken[key].reverse()
                compare('unverified', physical=False, layout=broken)
        with _isolated_edit():
            from .test_rack_local_storage import _attempt
            _attempt(self.plan)
            compare('unverified')
        for case in INTRUSIONS:
            with self.subTest(inventory=case), _isolated_edit():
                _intrusion(self, case)
                compare('unverified')
        cell = self.plan.locality_ranges.filter(port_count=3).first()
        with _isolated_edit():
            self.assertEqual(self.plan.locality_ranges.filter(pk=cell.pk).update(
                physical_sequence=cell.physical_sequence[::-1]), 1)
            compare('unverified')
        with _isolated_edit():
            Interface.objects.filter(device__name='a-01', name='E1/8').update(enabled=False)
            compare('unverified')
        with _isolated_edit():
            Rack.objects.filter(name='rack-01').update(u_height=43)
            compare('unverified')
        compare('consistent', physical=True)
        assert_physical(self, self.plan, local=local, outside=self.outside)

    def seed(self, ref, site, state, counts, inventory, *, receipt=None, attempt=None, omit_receipt=False):
        mode = ref['mode']
        data = dict(id=ref['attempt_id'], plan=self.plan, mode=mode, request_id=ref['request_id'],
                    actor_id=self.user.pk, design=ref['layout'], destination={'id': site.pk, 'slug': site.slug},
                    ownership={'empty': True}, status='succeeded', finished_at=timezone.now())
        # Only synthetic evidence has a backdated admission. No generator clock is patched.
        with patch('django.utils.timezone.now', return_value=state.generated_at - timedelta(seconds=1)):
            owner = RackAttempt.objects.create(**{**data, **(attempt or {})})
        self.assertEqual(GenerationState.objects.filter(pk=state.pk).update(rack_generation_id=ref['generation_id']), 1)
        if not omit_receipt:
            values = dict(generation_id=ref['generation_id'], attempt=owner, state=state, plan=self.plan,
                          device_count=counts[0], interface_count=counts[1], cable_count=counts[2],
                          mode=mode, site_id=site.pk, site_slug=site.slug, accepted_at=state.generated_at,
                          manifest=inventory, snapshot_digest=ref['snapshot_digest'])
            RackAcceptance.objects.create(**{**values, **(receipt or {})})
        return state
