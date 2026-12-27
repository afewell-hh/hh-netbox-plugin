"""#827 · rollback-only replacement contract, decision 8117651503.

The single RED entry runs named scenarios in separate savepoints once the
private service exists. Missing code is ONE unmet prerequisite. The ordinary
controls below exercise the witnesses now, without a second implementation.
"""
from contextlib import contextmanager
from importlib import import_module
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from django.db import connections, transaction
from django.test import TestCase

from core.models import Job
from dcim.models import (
    Cable, CableTermination, Device, Interface, InterfaceTemplate, InventoryItem, Rack,
    RackReservation, Site,
)

from netbox_hedgehog.jobs.device_generation import DeviceGenerationJob
from netbox_hedgehog.models.topology_planning import (
    GenerationState, NamingTemplate, PlanLocalityRange, PlanSwitchClass,
)
from netbox_hedgehog.services.device_generator import DeviceGenerator

from . import test_rack_local_drafts as drafts
from . import test_rack_local_lifecycle as lifecycle
from . import test_rack_local_physical as physical
from .test_rack_local_authoring import LOCAL, _second_draft
from .test_rack_local_boundaries import _observe_writes
from .test_rack_local_commands import _stored
from .test_rack_local_lifecycle import _rows
from .test_rack_local_safety import CHANGE, DCIM, SafetyChecks
from .test_rack_local_transaction_inventory import assert_physical, assert_test_target, inventory_ids, ordinary


def _snapshot():
    # _stored includes all unfiltered Device.tags.through rows. NetBox uses
    # the same generic extras.TaggedItem for these models. Fail if that changes.
    for model in (Rack, Cable, Interface):
        if model.tags.through is not Device.tags.through:
            raise AssertionError(f'Extend tag snapshot for {model.__name__}')
    return {**_stored(), **_rows(InventoryItem, NamingTemplate)}


def _unchanged(test, before):
    after = _snapshot()
    test.assertEqual([name for name in before if before[name] != after[name]], [], 'changed stored rows')


@contextmanager
def _isolated_edit():
    with transaction.atomic():
        try:
            yield
        finally:
            transaction.set_rollback(True)


@contextmanager
def _observe_effects(test):
    """Observe transient registrations even when a savepoint discards them."""
    db = connections['default']
    with patch.object(db, 'on_commit', wraps=db.on_commit) as registered, \
            patch.object(DeviceGenerationJob, 'enqueue', side_effect=AssertionError('unexpected dispatch')) as job:
        try:
            with test.captureOnCommitCallbacks(execute=False) as surviving:
                yield registered
        finally:
            job.assert_not_called()
            test.assertEqual(surviving, [])


class Interrupted(Exception):
    pass


@contextmanager
def _after_first_cable(test, plan, old, seen):
    """Call through to NetBox. An early exception can never count as the witness."""
    original = Cable.save

    def save(cable, *args, **kwargs):
        adding = cable._state.adding
        result = original(cable, *args, **kwargs)
        if adding:
            test.assertNotIn(cable.pk, old[Cable])
            test.assertEqual(Cable.objects.get(pk=cable.pk).custom_field_data['hedgehog_plan_id'], str(plan.pk))
            through = CableTermination.objects.filter(cable=cable)
            test.assertEqual(through.count(), 2)
            test.assertFalse(through.exclude(termination_type=ContentType.objects.get_for_model(Interface)).exists())
            ends = list(through.values_list('cable_end', 'termination_id'))
            test.assertCountEqual([side for side, pk in ends], ['A', 'B'])
            test.assertEqual(len({pk for side, pk in ends}), 2)
            for side, pk in ends:
                port = Interface.objects.get(pk=pk)
                test.assertEqual((port.cable_id, port.cable_end), (cable.pk, side))
                test.assertEqual(through.get(cable_end=side)._device_id, port.device_id)
                test.assertNotIn(pk, old[Interface])
            _gone(test, old)
            test.assertTrue(Site.objects.filter(slug='hedgehog').exists())
            seen.append(cable.pk)
            raise Interrupted('after both ends')
        return result

    with patch.object(Cable, 'save', save):
        yield


def _gone(test, old):
    for model, ids in old.items():
        test.assertFalse(model.objects.filter(pk__in=ids).exists(), f'old {model.__name__} survived')


def _new_ids(outside):
    return {model: ids - outside[model] for model, ids in inventory_ids().items()}


def _intrusion(test, case):
    """Mutate only a synthetic inventory, then let the real operation inspect it."""
    rack = Rack.objects.get(name='rack-02')
    host = Device.objects.get(name='h-07')
    spare = Interface.objects.get(device__name='a-01', name='E1/8')
    test.assertIsNone(spare.cable_id)
    port = Interface.objects.get(device__name='h-01', name='mgmt-p0')
    if case == 'spare identity':
        # Keep the same visible inventory but exchange a previously free port's PK.
        original = spare.pk
        fields = ('device_id', 'name', 'type', 'enabled', 'custom_field_data')
        values = Interface.objects.values(*fields).get(pk=original)
        spare.delete()
        replacement = Interface.objects.create(**values)
        test.assertEqual(Interface.objects.values(*fields).get(pk=replacement.pk), values)
        test.assertNotEqual(original, replacement.pk)
        test.assertFalse(Interface.objects.filter(pk=original).exists())
    elif case == 'manual interface':
        Interface.objects.create(device=host, name='user-port', type='1000base-t')
    elif case == 'inventory item':
        InventoryItem.objects.create(device=host, name='user-item')
    elif case == 'foreign locality':
        cell = test.plan.locality_ranges.filter(rack=rack).first()
        test.assertEqual(PlanLocalityRange.objects.filter(pk=cell.pk).update(plan=test.other), 1)
    elif case == 'reservation':
        RackReservation.objects.create(rack=rack, units=[4], user=test.user, description='user reservation')
    elif case in ('occupant', 'untagged occupant'):
        fields = {} if case == 'occupant' else {'hedgehog_plan_id': str(test.plan.pk)}
        Device.objects.create(site=host.site, role=host.role, device_type=host.device_type, name='foreign-827',
                              rack=rack, face='front', position=5, status='active', custom_field_data=fields)
    elif case == 'missing tag':
        rack.tags.clear()
    elif case == 'crossing':
        outside = Device.objects.create(site=host.site, role=host.role, device_type=host.device_type,
                                        name='foreign-827', status='active')
        other = Interface.objects.create(device=outside, name='manual', type=spare.type)
        cable = Cable(a_terminations=[spare], b_terminations=[other])
        cable.save()
        test.assertEqual(CableTermination.objects.filter(cable=cable).count(), 2)
    elif case == 'side':
        test.assertEqual(Interface.objects.filter(pk=port.pk).update(cable_end=port.opposite_cable_end), 1)
    elif case == 'device cache':
        end = CableTermination.objects.filter(cable_id=port.cable_id, termination_id=port.pk)
        test.assertEqual(end.update(_device_id=host.pk), 1)
    else:
        test.fail(case)


INTRUSIONS = ('spare identity', 'manual interface', 'inventory item', 'foreign locality', 'reservation',
              'occupant', 'untagged occupant', 'missing tag', 'crossing', 'side', 'device cache')


class ScenarioInputs(SafetyChecks):
    _plan = lifecycle.RackLocalLifecycleTests._plan
    _choose = drafts.RackDraftTests._choose
    _change = physical.RackPhysicalTests._change

    def prepare(self, *, pooled=False, case='R2'):
        assert_test_target(self)
        lifecycle.RackLocalLifecycleTests.setUp(self)
        self.editor = self.user
        self.inputs = physical._inputs()
        self.plan = self._plan(case, local=not pooled)
        self.other = _second_draft(self.plan).plan
        self._actor()
        self.outside = inventory_ids()
        self.server = self.plan.server_classes.get()
        self.management = self.server.connections.get(connection_id='management')

    def choose_local(self):
        # Real scoped generation grants do not confer connection-edit rights.
        self.client.force_login(self.editor)
        self._choose(self.plan, LOCAL)
        self.client.force_login(self.user)


class WitnessTests(ScenarioInputs, TestCase):
    def test_real_pooled_intrusions_are_observable(self):
        self.prepare(pooled=True)
        with _observe_effects(self) as registered:
            ordinary(self, self.plan)
            self.choose_local()
        registered.assert_not_called()
        self.plan.server_classes.update(quantity=6)
        before = _snapshot()
        for case in INTRUSIONS:
            with self.subTest(case=case), _isolated_edit():
                _intrusion(self, case)
                with self.assertRaisesRegex(AssertionError, 'changed stored rows'):
                    _unchanged(self, before)
                if case == 'missing tag':
                    through = Device.tags.through.__name__
                    self.assertEqual(len(before[through]) - len(_snapshot()[through]), 1)
                    self.assertFalse(Rack.objects.get(name='rack-02').tags.exists())
                if case == 'spare identity':
                    # Only the before/after comparison catches this. The new
                    # global set still equals outside plus the current footprint.
                    assert_physical(self, self.plan, local=False, outside=self.outside)
            _unchanged(self, before)

    def test_first_complete_cable_fault_inside_real_pooled_replacement(self):
        self.prepare(pooled=True)
        ordinary(self, self.plan)
        old = _new_ids(self.outside)
        before = _snapshot()
        seen = []
        with _after_first_cable(self, self.plan, old, seen), self.assertRaisesRegex(Interrupted, 'after both ends'):
            DeviceGenerator(self.plan).generate_all()
        self.assertEqual(len(seen), 1)
        _unchanged(self, before)
        assert_physical(self, self.plan, local=False, outside=self.outside)

    def test_final_inventory_fault_after_ordinary_tagging(self):
        self.prepare(pooled=True)
        ordinary(self, self.plan)
        old = _new_ids(self.outside)
        before = _snapshot()
        seen = []
        original = DeviceGenerator._tag_objects

        def after_tags(writer, *args, **kwargs):
            original(writer, *args, **kwargs)
            connections['default'].check_constraints()
            _gone(self, old)
            seen.append(assert_physical(self, self.plan, local=False, outside=self.outside))
            raise Interrupted('complete pooled inventory')

        with patch.object(DeviceGenerator, '_tag_objects', after_tags), \
                self.assertRaisesRegex(Interrupted, 'complete pooled inventory'):
            DeviceGenerator(self.plan).generate_all()
        self.assertEqual(len(seen), 1)
        _unchanged(self, before)
        assert_physical(self, self.plan, local=False, outside=self.outside)

    def test_rolled_back_write_and_callback_are_observable(self):
        self.prepare()
        before = _snapshot()
        with _observe_effects(self) as registered, _observe_writes() as writes, _isolated_edit():
            self.plan.server_classes.update(quantity=6)
            transaction.on_commit(lambda: self.fail('callback executed'))
        self.assertTrue(any('UPDATE' in sql for sql in writes))
        registered.assert_called_once()
        _unchanged(self, before)


class PrivateTransactionTests(ScenarioInputs, TestCase):
    """The proposed private API has no commit mode or public caller.

    proof(plan_id, actor_id) yields a scope. witness_pooled() only surrounds
    the real ordinary creation from empty. admit() returns an immutable
    scope-bound authorization. replace(admission) owns its own savepoint.
    Refused.errors follows the existing rack_calculation diagnostic shape.
    _cleanup is the single private destructive boundary observed by quiet().
    Scope, ownership and busy are internal reasons, not new public diagnostics.
    """

    def test_private_transaction(self):
        assert_test_target(self)
        name = 'netbox_hedgehog.services.rack_transaction'
        try:
            self.service = import_module(name)
        except ModuleNotFoundError as exc:
            if exc.name != name:
                raise
            self.fail(f'BLOCKED #827: {name} is absent. No private scenarios executed.')
        # Subtests are independent synthetic fixtures, never separate RED claims
        # for a missing import. Reuse no grants, generated PKs or admissions.
        scenarios = [
            (self.fresh, {}), (self.pooled_resize, {}), (self.nic_index, {}),
            (self.fresh, {'hosts': 10}), (self.fresh, {'height': 13}),
            (self.scope_exit, {}), (self.unwitnessed, {}), (self.admission_identity, {}),
            (self.input_drift, {}), (self.authorization, {}), (self.site_and_state, {}),
            (self.ownership, {}),
            *((self.invalid, {'case': case}) for case in ('N1', 'N2', 14, 15)),
            *((self.late_fault, {'stage': stage, 'pooled': pooled})
              for stage in ('cable', 'final') for pooled in (False, True)),
        ]
        for scenario, options in scenarios:
            with self.subTest(scenario=scenario.__name__, **options), _isolated_edit():
                self.client = self.client_class()
                scenario(**options)

    @contextmanager
    def scope(self):
        before = _snapshot()
        db = connections['default']
        outer = tuple(db.savepoint_ids)
        try:
            with _observe_effects(self) as registrations:
                with self.service.proof(plan_id=self.plan.pk, actor_id=self.user.pk) as session:
                    self.assertEqual(tuple(db.savepoint_ids[:-1]), outer)
                    self.assertIsNotNone(db.savepoint_ids[-1])
                    yield session
        finally:
            self.assertEqual(tuple(db.savepoint_ids), outer)
            _unchanged(self, before)
            registrations.assert_not_called()

    def pooled(self, session):
        with session.witness_pooled():
            ordinary(self, self.plan)
        pairs = assert_physical(self, self.plan, local=False, outside=self.outside)
        self.choose_local()
        return pairs

    def quiet(self, operation):
        before = _snapshot()
        with _observe_effects(self) as callbacks, _observe_writes() as writes, \
                patch.object(self.service, '_cleanup', wraps=self.service._cleanup) as cleanup:
            try:
                return operation()
            finally:
                self.assertEqual(writes, [], 'attempted DML')
                cleanup.assert_not_called()
                callbacks.assert_not_called()
                _unchanged(self, before)

    def refused(self, operation, code):
        with self.assertRaises(self.service.Refused) as caught:
            self.quiet(operation)
        errors = caught.exception.errors
        self.assertTrue(errors)
        self.assertEqual({item['code'] for item in errors}, {'rack_local_' + code})
        return errors

    def replace(self, session, **options):
        admission = self.quiet(session.admit)
        self.assertIsNotNone(admission)
        old = _new_ids(self.outside)
        # A successful proof only stages new quantities. The old accepted
        # counts and snapshot must stay intact, including across 7 -> 6 -> 7.
        before = _rows(GenerationState, PlanSwitchClass, Job)
        db = connections['default']
        with patch.object(db, 'check_constraints', wraps=db.check_constraints) as checked:
            session.replace(admission)
        checked.assert_called()
        self.assertEqual(_rows(GenerationState, PlanSwitchClass, Job), before)
        _gone(self, old)
        return assert_physical(self, self.plan, local=True, outside=self.outside, **options)

    def fresh(self, hosts=7, height=1):
        self.prepare()
        if hosts == 10:
            physical._ordering_draft(self.plan, self.inputs['ordering'])
        if height != 1:
            physical._write(self.server.server_device_type, u_height=height)
        self.assertFalse(Site.objects.filter(slug='hedgehog').exists())
        with self.scope() as session:
            self.replace(session, hosts=hosts, height=height)

    def pooled_resize(self):
        self.prepare(pooled=True)
        with self.scope() as session:
            original = self.pooled(session)
            first = self.replace(session)
            self.assertEqual((len(original & first), len(original - first), len(first - original)), (16, 4, 6))
            self.assertEqual(self.replace(session), first)
            physical._write(self.server, quantity=6)
            smaller = self.replace(session, hosts=6)
            self.assertEqual(first - smaller, {
                ('h-07/mgmt-p0', 'l-03/E1/1'), ('a-01/E1/7', 'h-07/data-p0'),
                ('l-03/E1/5', 'm-01/E1/3'), ('l-03/E1/6', 'm-02/E1/3'),
            })
            self.assertFalse(Rack.objects.filter(name='rack-02').exists())
            physical._write(self.server, quantity=7)
            self.assertEqual(self.replace(session), first)

    def nic_index(self):
        self.prepare()
        InterfaceTemplate.objects.create(module_type=self.management.nic.module_type, name='p1', type='1000base-t')
        with self.scope() as session:
            first = self.replace(session, index=0)
            physical._write(self.management, port_index=1)
            second = self.replace(session, index=1)
            self.assertEqual((len(first & second), len(first - second), len(second - first)), (15, 7, 7))
            physical._write(self.management, port_index=0)
            self.assertEqual(self.replace(session, index=0), first)

    def scope_exit(self):
        self.prepare()
        with self.assertRaisesRegex(Interrupted, 'outside writer'):
            with self.scope() as session:
                self.replace(session)
                raise Interrupted('outside writer')
        with self.scope() as session:
            admission = self.quiet(session.admit)
        self.refused(lambda: session.replace(admission), 'scope')
        self.refused(session.admit, 'scope')
        with self.scope() as another:
            self.refused(lambda: another.replace(admission), 'scope')
            self.refused(lambda: another.replace(None), 'scope')
            self.refused(lambda: another.replace({'plan_id': self.plan.pk}), 'scope')

    def unwitnessed(self):
        self.prepare(pooled=True)
        ordinary(self, self.plan)
        self.choose_local()
        with self.scope() as session:
            self.refused(session.admit, 'ownership')

    def admission_identity(self):
        self.prepare()
        other = get_user_model().objects.create_user(username='second-operator')
        for grant in self.grants.values():
            grant.users.add(other)
        self.assertTrue(other.has_perm(CHANGE, self.plan) and all(other.has_perm(p) for p in DCIM))
        with self.scope() as session:
            ticket = self.quiet(session.admit)
            with self.service.proof(plan_id=self.plan.pk, actor_id=other.pk) as alternate:
                self.refused(lambda: alternate.replace(ticket), 'scope')
            self.replace(session)
            self.refused(lambda: session.replace(ticket), 'stale')

    def invalid(self, case):
        self.prepare(case=case if isinstance(case, str) else 'R2')
        if isinstance(case, int):
            physical._write(self.server.server_device_type, u_height=case)
        with self.scope() as session:
            if isinstance(case, int):
                errors = self.refused(session.admit, 'space')
                if case == 14:
                    self.assertCountEqual([e['rack'] for e in errors], ['rack-00', 'rack-01'])
                else:
                    self.assertIn('42U', errors[0]['error'])
            else:
                errors = self.refused(session.admit, 'capacity')
                racks = ['rack-00', 'rack-01'] if case == 'N1' else ['rack-00']
                self.assertEqual([e['rack'] for e in errors], racks)
                for error in errors:
                    self.assertEqual((error['switch_class'], error['fabric'], error['zone']), ('l', 'management', 'oob'))
                    self.assertIs(type(error['required']), int)
                    self.assertIs(type(error['available']), int)
                    self.assertEqual((error['required'], error['available']), (3, 2))
                    self.assertIn(f"{error['rack']} needs 3 management ports on l/oob. Only 2 are available.",
                                  error['error'])

    def input_drift(self):
        self.prepare()
        with self.scope() as session:
            for case in (*self.inputs['individual_changes_after_valid_opt_in'], 'same-template', 'zone'):
                with self.subTest(drift=case), _isolated_edit():
                    admission = self.quiet(session.admit)
                    if case == 'same-template':
                        template = InterfaceTemplate.objects.get(device_type__slug='access-827', name='E1/4')
                        pk, device = template.pk, template.device_type
                        template.delete()
                        new = InterfaceTemplate.objects.create(device_type=device, name='E1/4', type='1000base-t')
                        self.assertNotEqual(new.pk, pk)
                    elif case == 'zone':
                        physical._write(self.management.target_zone, zone_name='other-oob')
                    else:
                        self._change(self.plan, case)
                    self.refused(lambda: session.replace(admission), 'stale')
            self.replace(session)

    def authorization(self):
        self.prepare()
        with self.scope() as session:
            for change in (*DCIM, 'scope', 'inactive', 'missing'):
                with self.subTest(change=change), _isolated_edit():
                    admission = self.quiet(session.admit)
                    if change == 'scope':
                        self._rescope()
                    elif change in DCIM:
                        self._revoke(change)
                    elif change == 'inactive':
                        get_user_model().objects.filter(pk=self.user.pk).update(is_active=False)
                    else:
                        get_user_model().objects.filter(pk=self.user.pk).delete()
                    # Access must fail before revealing even an obvious collision.
                    Site.objects.create(name='Hedgehog', slug='private-site')
                    for operation in (session.admit, lambda: session.replace(admission)):
                        with self.assertRaises(PermissionDenied) as denied:
                            self.quiet(operation)
                        self.assertNotIn('private-site', str(denied.exception))
                        self.assertNotIn('Hedgehog', str(denied.exception))
            self.replace(session)

    def site_and_state(self):
        self.prepare()
        with self.scope() as session:
            for status in ('queued', 'in_progress'):
                with self.subTest(status=status), _isolated_edit():
                    admission = self.quiet(session.admit)
                    GenerationState.objects.create(plan=self.plan, status=status, snapshot={},
                                                   device_count=0, cable_count=0, interface_count=0)
                    self.refused(session.admit, 'busy')
                    self.refused(lambda: session.replace(admission), 'busy')
            admitted = self.quiet(session.admit)
            site = Site.objects.create(name='Hedgehog', slug='hedgehog')
            self.refused(lambda: session.replace(admitted), 'stale')
            bound = self.quiet(session.admit)
            Site.objects.filter(pk=site.pk).update(slug='was-hedgehog')
            Site.objects.create(name='new destination', slug='hedgehog')
            self.refused(lambda: session.replace(bound), 'stale')

    def ownership(self):
        self.prepare(pooled=True)
        with self.scope() as session:
            self.pooled(session)
            physical._write(self.server, quantity=6)
            for case in INTRUSIONS:
                with self.subTest(intrusion=case), _isolated_edit():
                    admission = self.quiet(session.admit)
                    _intrusion(self, case)
                    self.refused(lambda: session.replace(admission), 'ownership')
                    self.refused(session.admit, 'ownership')
            self.replace(session, hosts=6)

    def late_fault(self, stage, pooled):
        self.prepare(pooled=pooled)
        with self.scope() as session:
            if pooled:
                self.pooled(session)
            else:
                self.assertFalse(Site.objects.filter(slug='hedgehog').exists())
            old = _new_ids(self.outside)
            self.assertEqual(bool(old[Device]), pooled)
            self.assertEqual(bool(old[Cable]), pooled)
            before = _snapshot()
            admission = self.quiet(session.admit)
            seen = []
            if stage == 'cable':
                fault = _after_first_cable(self, self.plan, old, seen)
                message = 'after both ends'
            else:
                # Wrap a real, successful deferred constraint check. Fail only
                # after verifying the entire changed inventory inside the writer.
                db = connections['default']
                original = db.check_constraints

                def checked(*args, **kwargs):
                    original(*args, **kwargs)
                    _gone(self, old)
                    seen.append(assert_physical(self, self.plan, local=True, outside=self.outside))
                    raise Interrupted('after all tags and locality')

                fault = patch.object(db, 'check_constraints', checked)
                message = 'after all tags and locality'
            with fault, self.assertRaisesRegex(Interrupted, message):
                session.replace(admission)
            self.assertEqual(len(seen), 1)
            _unchanged(self, before)
            self.replace(session)
