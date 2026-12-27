"""DIET-827 safety RED. See #827 comments 8112312036 and 8112355398.

Use the shipped permission backend, HTTP entry points and job handler. The
captured dispatch is not a broker, a separate worker or a concurrency proof.
"""
from contextlib import contextmanager
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.contrib.messages import ERROR, get_messages
from django.db import transaction
from django.test import TestCase
from django.urls import reverse
from django.utils.html import escape

from core.models import Job
from dcim.models import Device, DeviceType, InterfaceTemplate, Rack
from users.models import ObjectPermission

from netbox_hedgehog.jobs.device_generation import DeviceGenerationJob
from netbox_hedgehog.models.topology_planning import (
    GenerationState, PlanServerClass, PlanServerConnection, PlanServerNIC, PlanSwitchClass,
    SwitchPortZone, TopologyPlan,
)
from netbox_hedgehog.services.device_generator import DeviceGenerator
from netbox_hedgehog.utils.snapshot_builder import build_plan_snapshot
from netbox_hedgehog.utils.topology_calculations import update_plan_calculations

from . import test_rack_local_lifecycle as lifecycle
from .rack_local_fixture import build_legacy_plan
from .test_rack_local_authoring import LOCAL as POLICY, PREFIX, _HiddenInputs, _management, _second_draft
from .test_rack_local_contract import FRONTEND, LOCAL, MGMT_UPLINKS, PhysicalChecks
from .test_rack_local_lifecycle import _dispatch, _evidence, _inventory, _rows, _url
from .test_rack_local_physical import POOLED_SEVEN


CHANGE = 'netbox_hedgehog.change_topologyplan'
DCIM = (
    'dcim.add_device', 'dcim.delete_device', 'dcim.add_interface', 'dcim.add_cable',
    'dcim.delete_cable', 'dcim.add_rack', 'dcim.delete_rack',
)


def _drafts():
    return _rows(TopologyPlan, PlanServerClass, PlanServerNIC, PlanServerConnection, SwitchPortZone)


def _stored():
    return {**_drafts(), **_evidence(), **_rows(Device.tags.through)}


def _result(state):
    return state.snapshot, state.device_count, state.interface_count, state.cable_count


@contextmanager
def _observe(method):
    """Call through, including when the subsequent transaction rolls back."""
    original = getattr(DeviceGenerator, method)
    with patch.object(DeviceGenerator, method, autospec=True, side_effect=original) as calls:
        yield calls


@contextmanager
def _fail_after_job_insert():
    """Let NetBox persist a real Job, then interrupt submission before dispatch."""
    original = Job.save
    inserted = []

    def save(job, *args, **kwargs):
        adding = job._state.adding
        result = original(job, *args, **kwargs)
        if adding:
            inserted.append(Job.objects.values('pk', 'user_id', 'name').get(pk=job.pk))
            raise RuntimeError('submission-827')
        return result

    with patch.object(Job, 'save', autospec=True, side_effect=save):
        yield inserted


class SafetyChecks(PhysicalChecks):
    # Reuse the reviewed dispatch observer and handler without inheriting tests.
    _enqueue = lifecycle.RackLocalLifecycleTests._enqueue
    _handle = lifecycle.RackLocalLifecycleTests._handle
    _calculate = lifecycle.RackLocalLifecycleTests._calculate
    _sync = lifecycle.RackLocalLifecycleTests._sync

    def _actor(self, *, other=False, rights=DCIM):
        scoped = self.other if other else self.plan
        self.user = get_user_model().objects.create_user(username='operator-827')
        self.grants = {}
        for perm in (CHANGE, *rights):
            app, code = perm.split('.')
            action, model = code.split('_', 1)
            grant = ObjectPermission.objects.create(
                name='827-' + code, actions=['view', action] if perm == CHANGE else [action],
                constraints={'pk': scoped.pk} if perm == CHANGE else None,
            )
            grant.object_types.add(ContentType.objects.get(app_label=app, model=model))
            grant.users.add(self.user)
            self.grants[perm] = grant
        self._check_actor(scoped, rights)
        self.client.force_login(self.user)

    def _check_actor(self, scoped, rights):
        actor = get_user_model().objects.get(pk=self.user.pk)
        self.assertFalse(actor.is_superuser)
        self.assertTrue(actor.has_perm(CHANGE))
        self.assertEqual([actor.has_perm(CHANGE, p) for p in (self.plan, self.other)],
                         [p.pk == scoped.pk for p in (self.plan, self.other)])
        self.assertEqual({p for p in DCIM if actor.has_perm(p)}, set(rights))

    def _deny(self, action):
        before = _stored()
        with self.captureOnCommitCallbacks(execute=False) as callbacks, _observe('__init__') as writer:
            response = self.client.post(_url(self.plan, action))
        self.assertEqual((response.status_code, writer.call_count, len(_dispatch(callbacks))),
                         (403, 0, 0))
        self.assertEqual(_stored(), before)

    def _each_missing(self, action, rights):
        for missing in rights:
            with self.subTest(missing=missing), transaction.atomic():
                self._actor(rights=set(DCIM) - {missing})
                self._deny(action)
                transaction.set_rollback(True)

    def _run_fresh(self, dispatch):
        # A real worker reloads the Job. Do not reuse the HTTP user's permission cache.
        dispatch.keywords['job'] = Job.objects.get(pk=dispatch.keywords['job'].pk)
        self.assertEqual(dispatch.keywords['job'].user_id, self.user.pk)
        return self._handle(dispatch)

    def _occupant(self, *, matching_id):
        rack = Rack.objects.get(name='rack-00', custom_field_data__hedgehog_plan_id=str(self.plan.pk))
        host = rack.devices.get(name='h-01')
        extra = Device.objects.create(
            name='manual-827', device_type=host.device_type, role=host.role, site=rack.site,
            status='active', rack=rack, position=10, face='front',
            custom_field_data={'hedgehog_plan_id': str(self.plan.pk)} if matching_id else {},
        )
        extra.refresh_from_db()
        self.assertEqual(extra.rack_id, rack.pk)
        self.assertFalse(extra.tags.filter(slug=DeviceGenerator.DEFAULT_TAG_SLUG).exists())
        self.assertEqual(extra.custom_field_data.get('hedgehog_plan_id'), str(self.plan.pk) if matching_id else None)

    def _calculate_only(self, expected):
        self._actor(rights=())
        self.assertIsNone(self.plan.switch_classes.get(switch_class_id='l').calculated_quantity)
        before = _drafts()
        switches = _rows(PlanSwitchClass)['PlanSwitchClass']
        with self.captureOnCommitCallbacks(execute=False) as callbacks, _observe('__init__') as writer:
            self._calculate(self.plan, expected)
        writer.assert_not_called()
        self.assertEqual(_dispatch(callbacks), [])
        self.assertEqual(_drafts(), before)
        updated = _rows(PlanSwitchClass)['PlanSwitchClass']
        for row in updated:
            if row['plan_id'] == self.plan.pk:
                self.assertIsNotNone(row.pop('calculated_quantity'))
        for row in switches:
            if row['plan_id'] == self.plan.pk:
                self.assertIsNone(row.pop('calculated_quantity'))
        self.assertEqual(updated, switches)

    def _owned_racks(self):
        return Rack.objects.filter(tags__slug=DeviceGenerator.DEFAULT_TAG_SLUG,
                                   custom_field_data__hedgehog_plan_id=str(self.plan.pk))

    def _preserved(self):
        return {**_drafts(), **_inventory(), **_rows(Device.tags.through, PlanSwitchClass)}

    def _revoke(self, permission):
        self.grants[permission].users.remove(self.user)
        self._check_actor(self.plan, set(DCIM) - {permission})

    def _rescope(self):
        grant = self.grants[CHANGE]
        grant.constraints = {'pk': self.other.pk}
        grant.save()
        self._check_actor(self.other, DCIM)

    @staticmethod
    def _spare_nic(plan):
        server = plan.server_classes.get()
        spare = PlanServerNIC(server_class=server, nic_id='spare', module_type=server.nics.get(nic_id='mgmt').module_type)
        spare.full_clean()
        spare.save()
        return spare

    def _snapshot_change(self, case, spare, accepted, *, local):
        # Change exactly one persisted column. In particular the spare NIC
        # already exists in the accepted plan. No timestamps or totals change.
        server = self.plan.server_classes.get()
        if case == 'nic':
            row = server.connections.get(connection_id='management')
            field, value = 'nic_id', spare.pk
        elif case == 'host_height':
            row = server.server_device_type
            field, value = 'u_height', 2
        else:
            row = InterfaceTemplate.objects.get(device_type__slug='access-827', name='E1/2')
            field, value = 'type', '100gbase-x-qsfp28'
        qs = type(row).objects.filter(pk=row.pk)
        initial = qs.values().get()
        self.assertNotEqual(initial[field], value)
        observed = _stored(), _rows(DeviceType, InterfaceTemplate)
        with transaction.atomic():
            self.assertEqual(qs.update(**{field: value}), 1)
            self.assertEqual(qs.values().get(), {**initial, field: value})
            state = GenerationState.objects.get(plan=self.plan)
            self.assertEqual(_result(state), _result(accepted))
            after_change = _stored(), _rows(DeviceType, InterfaceTemplate)
            current = build_plan_snapshot(state.plan)
            if local:
                self.assertIsInstance(current.get('rack_local_v1'), dict)
                self.assertTrue(current['rack_local_v1'])
                self.assertNotEqual(current.get('rack_local_v1'), accepted.snapshot['rack_local_v1'])
                self.assertTrue(state.is_dirty())
                self.assertNotEqual(state.sync_display_state(), 'in_sync')
            else:
                self.assertEqual(current, accepted.snapshot)
            self.assertEqual(_result(GenerationState.objects.get(plan=self.plan)), _result(accepted))
            self.assertEqual((_stored(), _rows(DeviceType, InterfaceTemplate)), after_change)
            transaction.set_rollback(True)
        self.assertEqual((_stored(), _rows(DeviceType, InterfaceTemplate)), observed)
        restored = GenerationState.objects.get(plan=self.plan)
        self.assertFalse(restored.is_dirty())
        self.assertEqual(restored.sync_display_state(), 'in_sync')


class LegacyAdmissionControls(SafetyChecks, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.plan = build_legacy_plan('R2')
        cls.other = _second_draft(cls.plan).plan

    def test_calculate_with_scoped_change_alone(self):
        self._calculate_only(2)

    def test_out_of_scope_calculate(self):
        self._actor(other=True)
        self._deny('recalculate')

    def test_out_of_scope_generate_update(self):
        self._actor(other=True)
        self._deny('generate_update')

    def test_generate_update_requires_each_dcim_right(self):
        self._each_missing('generate_update', DCIM)

    def test_generate_requires_both_rack_rights(self):
        self._each_missing('generate', ('dcim.add_rack', 'dcim.delete_rack'))

    def test_scoped_operator_can_queue_and_complete(self):
        self._actor()
        dispatch = self._enqueue(self.plan)
        with _observe('__init__') as writer, _observe('_cleanup_generated_objects') as cleanup:
            job = self._run_fresh(dispatch)
        self.assertEqual(job.status, 'completed', job.error)
        writer.assert_called_once()
        cleanup.assert_called_once()
        state = GenerationState.objects.get(plan=self.plan)
        self.assertEqual((state.job_id, state.status, state.device_count, state.cable_count),
                         (job.pk, 'generated', 14, 20))
        self.assert_terminations(self.plan, POOLED_SEVEN + FRONTEND + MGMT_UPLINKS[:4])


class LegacySafetyControls(SafetyChecks, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.plan = build_legacy_plan('R2')
        cls.other = _second_draft(cls.plan).plan
        cls.spare = cls._spare_nic(cls.plan)
        result = update_plan_calculations(cls.plan)
        if result['errors']:
            raise AssertionError(result['errors'])
        DeviceGenerator(cls.plan).generate_all()

    def setUp(self):
        self._actor()
        self.prior = GenerationState.objects.get(plan=self.plan)
        self.assertEqual((self.prior.status, self.prior.device_count, self.prior.cable_count),
                         ('generated', 14, 20))
        self.assert_terminations(self.plan, POOLED_SEVEN + FRONTEND + MGMT_UPLINKS[:4])
        self.assertEqual(self._owned_racks().count(), 3)
        self.assertFalse(self.prior.is_dirty())
        self.assertEqual(set(self.prior.snapshot),
                         {'server_classes', 'switch_classes', 'connections', 'port_zones', 'mclag_domains'})

    def test_legacy_snapshot_and_isolated_input_changes(self):
        # Characterize the current five-section comparison. These omissions
        # are exactly why it cannot establish a rack-local result.
        for case in ('nic', 'host_height', 'access_template'):
            with self.subTest(change=case):
                self._snapshot_change(case, self.spare, self.prior, local=False)

    def test_untagged_occupant_fixture_has_matching_plan_id(self):
        self._occupant(matching_id=True)
        self.assertEqual(self._owned_racks().get(name='rack-00').devices.count(), 4)

    def test_submission_fault_observes_real_insert_before_raising(self):
        # Fixture check only. This savepoint belongs to the test. The policy-on
        # POST must perform its own recovery without this savepoint.
        before = _stored()
        with self.captureOnCommitCallbacks(execute=False) as callbacks, _fail_after_job_insert() as inserted:
            with self.assertRaisesRegex(RuntimeError, 'submission-827'), transaction.atomic():
                DeviceGenerationJob.enqueue(name='fixture-827', user=self.user, plan_id=self.plan.pk)
        self.assertEqual(len(inserted), 1)
        self.assertEqual((inserted[0]['name'], inserted[0]['user_id']), ('fixture-827', self.user.pk))
        self.assertEqual(_dispatch(callbacks), [])
        self.assertEqual(_stored(), before)

    def test_revoke_one_right_after_real_queue_admission(self):
        dispatch = self._enqueue(self.plan)
        self._revoke('dcim.delete_rack')
        fresh = Job.objects.get(pk=dispatch.keywords['job'].pk)
        self.assertFalse(fresh.user.has_perm('dcim.delete_rack'))
        self.assertTrue(fresh.user.has_perm(CHANGE, self.plan))

    def test_rescope_after_real_queue_admission(self):
        dispatch = self._enqueue(self.plan)
        self._rescope()
        fresh = Job.objects.get(pk=dispatch.keywords['job'].pk)
        self.assertFalse(fresh.user.has_perm(CHANGE, self.plan))
        self.assertTrue(fresh.user.has_perm(CHANGE, self.other))

    def test_foreign_occupant_arriving_after_admission_stops_real_handler(self):
        dispatch = self._enqueue(self.plan)
        self._occupant(matching_id=False)
        before = self._preserved()
        with _observe('_cleanup_generated_objects') as cleanup:
            job = self._run_fresh(dispatch)
        cleanup.assert_not_called()
        self.assertEqual(job.status, 'errored')
        self.assertRegex(str(job.error), r'rack-00.*manual-827')
        self.assertEqual(GenerationState.objects.get(plan=self.plan).status, 'failed')
        self.assertEqual(self._preserved(), before)

    def test_scoped_sync_operator_can_replace_owned_inventory(self):
        ids = set(self._owned_racks().values_list('pk', flat=True))
        with _observe('__init__') as writer, _observe('_cleanup_generated_objects') as cleanup:
            response = self.client.post(_url(self.plan, 'generate'))
        writer.assert_called_once()
        cleanup.assert_called_once()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, self.plan.get_absolute_url())
        self.assertEqual(self._owned_racks().count(), 3)
        self.assertFalse(Rack.objects.filter(pk__in=ids).exists())
        self.assert_terminations(self.plan, POOLED_SEVEN + FRONTEND + MGMT_UPLINKS[:4])
        self.assertEqual(_result(GenerationState.objects.get(plan=self.plan)), _result(self.prior))


class LocalAdmissionTests(SafetyChecks, TestCase):
    def setUp(self):
        self.author = get_user_model().objects.create_user(username='draft-827', is_superuser=True, is_staff=True)
        self.client.force_login(self.author)
        self.plan = lifecycle.RackLocalLifecycleTests._plan(self, 'R2', local=True)
        self.other = _second_draft(self.plan).plan

    def test_local_calculate_with_scoped_change_alone(self):
        self._calculate_only(3)

    def test_local_out_of_scope_generate(self):
        self._actor(other=True)
        self._deny('generate')

    def test_local_out_of_scope_generate_update(self):
        self._actor(other=True)
        self._deny('generate_update')

    def test_local_generate_requires_each_dcim_right(self):
        self._each_missing('generate', DCIM)

    def test_local_generate_update_requires_each_dcim_right(self):
        self._each_missing('generate_update', DCIM)

    def _accepted(self):
        self._actor()
        self._calculate(self.plan, 3)
        state = self._sync(self.plan, LOCAL + FRONTEND + MGMT_UPLINKS)
        self.assertTrue(state.snapshot.get('rack_local_v1'))
        self.assertEqual(state.sync_display_state(), 'in_sync')
        self.assertEqual(self._owned_racks().count(), 3)
        return state

    def test_unchanged_scoped_worker_completes(self):
        self._actor()
        self._calculate(self.plan, 3)
        dispatch = self._enqueue(self.plan)
        job = self._run_fresh(dispatch)
        self.assertEqual(job.status, 'completed', job.error)
        state = GenerationState.objects.get(plan=self.plan)
        self.assertEqual((state.job_id, state.status, state.device_count, state.cable_count),
                         (job.pk, 'generated', 15, 22))
        self.assertTrue(state.snapshot.get('rack_local_v1'))
        self.assert_terminations(self.plan, LOCAL + FRONTEND + MGMT_UPLINKS)
        self.assertEqual(self._owned_racks().count(), 3)

    def _opt_out(self):
        # An authorized author changes the draft. Check the generation operator
        # separately, after the real blank edit, before touching any old racks.
        self.client.force_login(self.author)
        server = self.plan.server_classes.get()
        row = server.connections.get(connection_id='management')
        self.assertEqual(row.rack_policy, POLICY)
        url = reverse(PREFIX + 'edit', args=[row.pk])
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        hidden = _HiddenInputs(page)
        self.assertEqual(hidden.actions, [''])
        self.assertIn('csrfmiddlewaretoken', hidden.values)
        before = _evidence()
        initial = _drafts()
        response = self.client.post(url, {**hidden.values, **_management(server), 'rack_policy': ''})
        self.assertEqual(response.status_code, 302)
        row.refresh_from_db()
        self.assertEqual(row.rack_policy, '')
        for record in initial['PlanServerConnection']:
            if record['id'] == row.pk:
                record.update(rack_policy='', last_updated=row.last_updated)
        self.assertEqual(_drafts(), initial)
        self.assertEqual(_evidence(), before)
        self.client.force_login(self.user)

    def _remove_placement(self):
        accepted = self._accepted()
        self._opt_out()
        server = self.plan.server_classes.get()
        server.place_in_racks = False
        server.full_clean()
        server.save()
        self.assertFalse(self.plan.server_classes.filter(place_in_racks=True).exists())
        self.assertEqual(self._owned_racks().count(), 3)
        self.assertEqual(_result(GenerationState.objects.get(plan=self.plan)), _result(accepted))

    def test_authorized_cleanup_after_explicit_opt_out(self):
        self._remove_placement()
        ids = set(self._owned_racks().values_list('pk', flat=True))
        self._calculate(self.plan, 2)
        response = self.client.post(_url(self.plan, 'generate'))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, self.plan.get_absolute_url())
        self.assertFalse(Rack.objects.filter(pk__in=ids).exists())
        self.assertFalse(self._owned_racks().exists())
        state = GenerationState.objects.get(plan=self.plan)
        self.assertEqual((state.status, state.device_count, state.cable_count), ('generated', 14, 20))
        self.assertNotIn('rack_local_v1', state.snapshot)
        self.assertFalse(state.is_dirty())
        self.assert_terminations(self.plan, POOLED_SEVEN + FRONTEND + MGMT_UPLINKS[:4])

    def _cleanup_after_opt_out(self, action):
        self._remove_placement()
        self._revoke('dcim.delete_rack')
        self._deny(action)

    def test_generate_cannot_remove_old_racks_without_delete(self):
        self._cleanup_after_opt_out('generate')

    def test_generate_update_cannot_remove_old_racks_without_delete(self):
        self._cleanup_after_opt_out('generate_update')

    def test_policy_only_opt_out_invalidates_sync_and_wiring(self):
        state = self._accepted()
        self._opt_out()
        state.refresh_from_db()
        self.assertTrue(state.is_dirty())
        self.assertNotEqual(state.sync_display_state(), 'in_sync')
        self.client.force_login(self.author)
        response = self.client.get(_url(self.plan, 'export'))
        self.assertEqual(response.status_code, 400)
        self.assertNotIn('Content-Disposition', response)
        self.assertContains(response, 'rack_local_wiring_unsupported', status_code=400)

    def _worker_refusal(self, change, reason):
        accepted = self._accepted()
        dispatch = self._enqueue(self.plan)
        change()
        before = self._preserved()
        with _observe('_cleanup_generated_objects') as cleanup:
            job = self._run_fresh(dispatch)
        cleanup.assert_not_called()
        self.assertIn(job.status, ('failed', 'errored'))
        self.assertRegex(str(job.error) + str(job.log_entries), reason)
        state = GenerationState.objects.get(plan=self.plan)
        self.assertEqual((state.job_id, state.status), (job.pk, 'failed'))
        self.assertEqual(_result(state), _result(accepted))
        self.assertEqual(self._preserved(), before)

    def test_worker_rechecks_rack_delete(self):
        self._worker_refusal(lambda: self._revoke('dcim.delete_rack'), r'dcim\.delete_rack')

    def test_worker_rechecks_plan_scope(self):
        self._worker_refusal(self._rescope, r'change_topologyplan')

    def test_worker_rechecks_foreign_occupant(self):
        self._worker_refusal(lambda: self._occupant(matching_id=False), r'rack-00.*manual-827')

    def test_worker_matching_plan_id_without_ownership_tag_is_not_enough(self):
        self._worker_refusal(lambda: self._occupant(matching_id=True), r'rack-00.*manual-827')

    def test_late_handler_preserves_new_owner_and_accepted_result(self):
        accepted = self._accepted()
        dispatch = self._enqueue(self.plan)
        old_id = dispatch.keywords['job'].pk
        newer = DeviceGenerationJob.enqueue(name='new owner', user=self.user, plan_id=self.plan.pk)
        self.assertNotEqual(newer.pk, old_id)
        self.assertEqual(GenerationState.objects.filter(plan=self.plan, job_id=old_id).update(job=newer), 1)
        state = GenerationState.objects.get(plan=self.plan)
        self.assertEqual((state.job_id, _result(state)), (newer.pk, _result(accepted)))

        def protected():
            return self._preserved(), _rows(GenerationState), list(Job.objects.exclude(pk=old_id).order_by('pk').values())

        before = protected()
        with _observe('_cleanup_generated_objects') as cleanup:
            old = self._run_fresh(dispatch)
        cleanup.assert_not_called()
        self.assertIn(old.status, ('failed', 'errored'))
        self.assertIn('rack_local_stale', str(old.error) + str(old.log_entries))
        self.assertEqual(protected(), before)

    def test_failed_submission_preserves_last_generation(self):
        self._accepted()
        before = _stored()
        with self.captureOnCommitCallbacks(execute=False) as callbacks, _observe('__init__') as writer:
            with _fail_after_job_insert() as inserted:
                response = self.client.post(_url(self.plan, 'generate_update'))
        self.assertEqual(len(inserted), 1)
        self.assertEqual(inserted[0]['user_id'], self.user.pk)
        self.assertIn(self.plan.name, inserted[0]['name'])
        self.assertFalse(Job.objects.filter(pk=inserted[0]['pk']).exists())
        writer.assert_not_called()
        self.assertEqual(_dispatch(callbacks), [])
        self.assertEqual(_stored(), before)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, self.plan.get_absolute_url())
        page = self.client.get(response.url)
        errors = [str(m) for m in get_messages(page.wsgi_request) if m.level == ERROR]
        self.assertEqual(len(errors), 1, errors)
        self.assertRegex(errors[0], (
            r'(?i)(?:cannot|failed|unable|could not).*?(?:queue|submit|schedule)'
            r'|(?:queue|submission|scheduling).*failed'
        ))
        self.assertContains(page, escape(errors[0]))

    def test_local_snapshot_detects_individual_identity_changes(self):
        spare = self._spare_nic(self.plan)
        accepted = self._accepted()
        for case in ('nic', 'host_height', 'access_template'):
            with self.subTest(change=case):
                self._snapshot_change(case, spare, accepted, local=True)
