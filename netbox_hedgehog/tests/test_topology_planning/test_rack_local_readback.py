"""#827. Synthetic history around real native inventory inside rollback only."""
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from importlib import import_module
from uuid import uuid4

from dcim.models import DeviceRole, Interface, InterfaceTemplate, Rack, Site
from django.test import TestCase

from netbox_hedgehog.models.topology_planning import GenerationState, RackAcceptance
from netbox_hedgehog.services import _rack_design, _rack_manifest
from netbox_hedgehog.services.rack_calculation import Refused
from netbox_hedgehog.services.rack_policy import UNVERIFIED, pooled_blocker
from netbox_hedgehog.services.rack_transaction import proof

from . import test_rack_local_manifest as manifest
from .test_rack_local_boundaries import _observe_writes
from .test_rack_local_physical import _write
from .test_rack_local_storage import _attempt, _decision
from .test_rack_local_transaction import ScenarioInputs, _intrusion, _isolated_edit, _observe_effects
from .test_rack_local_transaction_inventory import assert_physical


class ReadbackTests(ScenarioInputs, TestCase):
    seed = manifest.ManifestTests.seed

    @contextmanager
    def installed(self, *, index=None):
        self.prepare()
        self.site = Site.objects.create(name='Hedgehog', slug='hedgehog')
        if index is not None:
            InterfaceTemplate.objects.create(module_type=self.management.nic.module_type,
                                             name='p1', type='1000base-t')
            _write(self.management, port_index=index)
        with proof(plan_id=self.plan.pk, actor_id=self.user.pk) as scope:
            self.snapshot = _rack_design.project(self.plan.pk)['snapshot']
            self.identities = dict(plan_id=self.plan.pk, actor_id=self.user.pk, site_id=self.site.pk,
                                   generation_id=uuid4(), attempt_id=uuid4(), request_id=uuid4())
            self.assertFalse(GenerationState.objects.filter(plan=self.plan).exists())
            admission = scope.admit()
            self.assertIsNone(admission.footprint)
            scope.replace(admission)
            assert_physical(self, self.plan, local=True, index=index, outside=self.outside)
            self.inventory = _rack_manifest.observe(self.plan.pk)
            self.assertEqual(len(self.inventory['interfaces']), 58 if index is None else 65)
            self.state = GenerationState.objects.create(
                plan=self.plan, snapshot=deepcopy(self.snapshot), device_count=15, interface_count=30, cable_count=22,
            )
            name = 'netbox_hedgehog.services._rack_readback'
            try:
                self.reader = import_module(name)
            except ModuleNotFoundError as exc:
                if exc.name != name:
                    raise
                self.fail('Missing private readback after real installation. No history check executed.')
            self.witness = self.reader.Witness(
                **self.identities, state_id=self.state.pk, accepted_at=self.state.generated_at,
                snapshot_digest=manifest._digest(self.snapshot), inventory_digest=manifest._digest(self.inventory),
            )
            yield

    def history(self, *, design=None, inventory=None, **options):
        # The earlier seeder calls its attempt payload "layout". Here the
        # attempt must carry the entire original design, including base rows.
        ref = dict(self.identities, mode='local', snapshot_digest=self.witness.snapshot_digest,
                   layout=self.snapshot if design is None else design)
        self.seed(ref, self.site, self.state, (15, 30, 22),
                  self.inventory if inventory is None else inventory, **options)

    def check(self, expected, **overrides):
        with _observe_writes() as writes, _observe_effects(self) as callbacks:
            actual = self.reader.readback(replace(self.witness, **overrides))
        self.assertEqual(writes, [])
        callbacks.assert_not_called()
        self.assertEqual(actual, expected)

    def test_full_design_and_physical_reference(self):
        with self.installed():
            self.history()
            self.check('consistent')
            self.assertEqual(pooled_blocker(self.plan), UNVERIFIED)
            self.state.refresh_from_db()
            self.assertEqual(self.state.sync_display_state(), 'snapshot_incomplete')
            self.assertIsNone(self.plan.last_generated_at)
            for field, wrong in [
                ('generation_id', uuid4()), ('request_id', uuid4()), ('attempt_id', uuid4()),
                ('state_id', self.state.pk + 1), ('plan_id', self.other.pk), ('site_id', self.site.pk + 1),
                ('actor_id', self.editor.pk), ('accepted_at', None), ('plan_id', True),
                ('snapshot_digest', '1' * 64), ('inventory_digest', '2' * 64),
            ]:
                with self.subTest(field=field):
                    self.check('unknown', **{field: wrong})
            self.check('consistent')

    def test_partial_cloned_or_rewritten_history_is_unknown(self):
        with self.installed():
            self.check('unknown')
            with _isolated_edit():
                self.history(omit_receipt=True)
                self.check('unknown')
            with _isolated_edit():
                other = GenerationState.objects.create(plan=self.other, snapshot=self.snapshot,
                                                       device_count=15, interface_count=30, cable_count=22)
                self.history(receipt={'state': other})
                self.check('unknown')
                self.check('unknown', plan_id=self.other.pk, state_id=other.pk)
            with _isolated_edit():
                # The protected FK prevents deleting a referenced state.
                # Give the other plan the only state, leaving none for ours.
                self.history()
                GenerationState.objects.filter(pk=self.state.pk).update(plan=self.other)
                self.assertFalse(GenerationState.objects.filter(plan=self.plan).exists())
                self.check('unknown')
                self.check('unknown', plan_id=self.other.pk)
            for changes in [
                dict(attempt={'plan': self.other}), dict(attempt={'actor_id': self.editor.pk}),
                dict(attempt={'status': 'failed'}), dict(attempt={'request_id': uuid4()}),
                dict(attempt={'base_generation_id': uuid4()}), dict(attempt={'destination': {'id': True}}),
                dict(receipt={'site_id': self.site.pk + 1}), dict(receipt={'cable_count': 21}),
                dict(receipt={'snapshot_digest': '0' * 64}),
                dict(inventory={**self.inventory, 'interfaces': self.inventory['interfaces'][:-1]}),
                dict(design=self.snapshot['rack_local_v1']['layout']),
            ]:
                with self.subTest(fields=list(changes)), _isolated_edit():
                    self.history(**changes)
                    self.check('unknown')
            for edit in ('reverse', 'wrong plan', 'version', 'base', 'marker', 'wrong template'):
                with self.subTest(edit=edit), _isolated_edit():
                    altered = deepcopy(self.snapshot)
                    local = altered['rack_local_v1']
                    if edit == 'reverse':
                        local['links'].reverse()
                    elif edit == 'wrong plan':
                        local['plan_id'] = self.other.pk
                    elif edit == 'version':
                        local['version'] = True
                    elif edit == 'base':
                        altered['server_classes'][0]['quantity'] = 6
                    elif edit == 'marker':
                        altered['rack_policy_drafts'] = None
                    else:
                        local['links'][0][0]['template_id'] += 1
                    self.history(design=altered)
                    self.check('unknown')  # only the attempted design changed
                with self.subTest(rewritten=edit), _isolated_edit():
                    self.assertEqual(GenerationState.objects.filter(pk=self.state.pk).update(snapshot=altered), 1)
                    self.history(design=altered, receipt={'snapshot_digest': manifest._digest(altered)})
                    self.check('unknown')  # all three agree, the retained digest differs
            self.history()
            for fields in [dict(rack_generation_id=None), dict(rack_generation_id=uuid4()),
                           dict(device_count=14), dict(status='queued'), dict(snapshot={})]:
                with self.subTest(state=fields), _isolated_edit():
                    self.assertEqual(GenerationState.objects.filter(pk=self.state.pk).update(**fields), 1)
                    self.check('unknown')
            with _isolated_edit():
                _attempt(self.plan)
                self.check('unknown')
            with _isolated_edit():
                Site.objects.filter(pk=self.site.pk).update(slug='elsewhere')
                self.check('unknown')
            self.check('consistent')

    def test_inventory_precedes_design_and_resists_reobserved_swap(self):
        with self.installed():
            with _isolated_edit():
                self.history()
                self.check('consistent')
                for model, key, fields in [
                    (Rack, dict(name='rack-02'), dict(u_height=41)),
                    (Interface, dict(device__name='a-01', name='E1/8'), dict(enabled=False)),
                ]:
                    with self.subTest(fields=fields), _isolated_edit():
                        self.assertEqual(model.objects.filter(**key).update(**fields), 1)
                        self.check('inventory_changed')
                with _isolated_edit():
                    # The manifest captures role_id. The role slug can change
                    # without touching any device row or its fingerprint.
                    self.assertEqual(DeviceRole.objects.filter(slug='leaf').update(slug='former-leaf'), 1)
                    self.assertEqual(_rack_manifest.observe(self.plan.pk), self.inventory)
                    self.check('inventory_changed')
                _write(self.server, quantity=6)
                self.check('design_changed')
                cell = self.plan.locality_ranges.filter(port_count=3).first()
                self.plan.locality_ranges.filter(pk=cell.pk).update(physical_sequence=cell.physical_sequence[::-1])
                self.check('inventory_changed')
            # Exchange E1/1 and E1/2 on a management leaf. Cable FK and
            # termination caches still agree. Every ID and count is retained.
            ports = Interface.objects.filter(device__name='l-02')
            first, second = (ports.get(name=f'E1/{n}').pk for n in (1, 2))
            for pk, name in ((first, 'temporary'), (second, 'E1/1'), (first, 'E1/2')):
                self.assertEqual(ports.filter(pk=pk).update(name=name), 1)
            after = _rack_manifest.observe(self.plan.pk)
            self.assertNotEqual(after, self.inventory)
            self.assertEqual([r['id'] for r in after['interfaces']], [r['id'] for r in self.inventory['interfaces']])
            with _isolated_edit():
                self.history()
                self.check('inventory_changed')
            self.history(inventory=after)
            self.check('unknown')
            self.check('inventory_changed', inventory_digest=manifest._digest(after))

    def test_blank_and_opt_out_only_change_the_draft(self):
        with self.installed():
            self.history()
            self.client.force_login(self.editor)
            self._choose(self.plan, '')
            self.check('design_changed')
            self.assertEqual(pooled_blocker(self.plan), UNVERIFIED)
            with _isolated_edit():
                self.server.connections.get(pk=self.management.pk).delete()
                self.assertFalse(self.server.connections.filter(pk=self.management.pk).exists())
                self.check('design_changed')
            frontend = self.server.connections.get(connection_id='frontend')
            for bad in (dict(generation_id=uuid4()), dict(connection_id=frontend.pk)):
                with self.subTest(bad=bad), _isolated_edit():
                    _decision(self.plan, **{**dict(generation_id=self.witness.generation_id,
                                                 connection_id=self.management.pk), **bad})
                    self.check('unknown')
            _decision(self.plan, generation_id=self.witness.generation_id, connection_id=self.management.pk,
                      actor_id=self.editor.pk)
            self.check('design_changed')
            with _isolated_edit():
                self.server.connections.get(pk=self.management.pk).delete()
                self.assertFalse(self.server.connections.filter(pk=self.management.pk).exists())
                self.check('unknown')
            with _isolated_edit():
                self.assertEqual(Rack.objects.filter(name='rack-02').update(u_height=41), 1)
                self.check('inventory_changed')
            self.choose_local()
            self.check('unknown')
            self.assertEqual(_rack_manifest.observe(self.plan.pk), self.inventory)
            self.assertEqual(RackAcceptance.objects.get(plan=self.plan).pk, self.witness.generation_id)
            self.assertEqual(pooled_blocker(self.plan), UNVERIFIED)

    def test_incomplete_ownership_is_unknown(self):
        with self.installed():
            self.history()
            for case in ('missing tag', 'crossing', 'side'):
                with self.subTest(case=case), _isolated_edit():
                    _intrusion(self, case)
                    with self.assertRaises(Refused) as caught:
                        _rack_manifest.observe(self.plan.pk)
                    self.assertEqual([e['code'] for e in caught.exception.errors], ['rack_local_ownership'])
                    self.check('unknown')
            self.check('consistent')

    def test_coherent_clone_and_malformed_witness_never_establish_agreement(self):
        with self.installed():
            # All first-result joins succeed, but the snapshot still names the original plan.
            with _isolated_edit():
                GenerationState.objects.filter(pk=self.state.pk).update(plan=self.other)
                self.state.refresh_from_db()
                ref = dict(self.identities, mode='local', snapshot_digest=self.witness.snapshot_digest,
                           layout=self.snapshot)
                self.seed(ref, self.site, self.state, (15, 30, 22), self.inventory,
                          attempt={'plan': self.other}, receipt={'plan': self.other})
                bound = _rack_manifest._first_result(
                    **{**self.identities, 'plan_id': self.other.pk}, mode='local',
                    state_id=self.state.pk, accepted_at=self.state.generated_at,
                )
                self.assertIsNotNone(bound)
                self.check('unknown', plan_id=self.other.pk)
            self.state.refresh_from_db()
            for key in ('layout', 'ports', 'slots', 'placements', 'profiles', 'servers', 'connections'):
                with self.subTest(key=key), _isolated_edit():
                    broken = deepcopy(self.snapshot)
                    local = broken['rack_local_v1']
                    if key == 'layout':
                        local['layout'].pop('free')
                    elif key == 'ports':
                        local['layout']['ports']['h-01/mgmt-p0'] = []
                    elif key == 'slots':
                        local['layout']['free'] = [[]]
                    elif key == 'placements':
                        local['placements'][0] = None
                    elif key == 'servers':
                        local['inputs']['servers'] *= 2
                    else:
                        local['inputs'][key] = [{}]
                    digest = manifest._digest(broken)
                    GenerationState.objects.filter(pk=self.state.pk).update(snapshot=broken)
                    self.history(design=broken, receipt={'snapshot_digest': digest})
                    # Deliberately violate the witness prerequisite. Refuse
                    # unusable structures even if the supplied hash matches.
                    self.check('unknown', snapshot_digest=digest)

    def test_p1_history_and_current_catalog_edits(self):
        with self.installed(index=1):
            self.history()
            self.check('consistent')
            _write(self.management, port_index=0)
            self.check('design_changed')
            _write(self.management, port_index=1)
            self.check('consistent')
            _write(self.management.target_zone, port_spec='1,2')
            invalid = _rack_design.project(self.plan.pk)
            self.assertEqual(invalid['kind'], 'invalid')
            self.assertEqual(invalid['errors'], ['rack_local_capacity'] * 2)
            self.check('design_changed')
            self.assertEqual(_rack_manifest.observe(self.plan.pk), self.inventory)
