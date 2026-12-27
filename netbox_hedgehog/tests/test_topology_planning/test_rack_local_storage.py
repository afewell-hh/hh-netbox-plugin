"""#827 private schema. Synthetic rows must never authorize physical operations."""
from datetime import timedelta
from io import StringIO
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError
from django.test import TestCase
from django.utils import timezone

from netbox_hedgehog.models.topology_planning import GenerationState, TopologyPlan
from netbox_hedgehog.services.rack_policy import pooled_blocker
from netbox_hedgehog.utils.snapshot_builder import build_plan_snapshot

from . import test_rack_local_lifecycle as lifecycle
from .rack_local_fixture import build_legacy_plan
from .test_rack_local_boundaries import _observe_writes
from .test_rack_local_history import _no_writes
from .test_rack_local_recovery import _stored
from .test_rack_local_safety import SafetyChecks
from .test_rack_local_transaction import _isolated_edit
from .test_rack_local_transaction_inventory import assert_physical, assert_test_target, ordinary


def _attempt(plan, **changes):
    from netbox_hedgehog.models.topology_planning import RackAttempt

    values = dict(plan=plan, actor_id=1, request_id=uuid4(), mode='local',
                  design={'version': 1, 'nic_index': 0}, destination={'site': None},
                  ownership={'empty': True}, status='running')
    return RackAttempt.objects.create(**{**values, **changes})


def _decision(plan, **changes):
    from netbox_hedgehog.models.topology_planning import RackOptOut

    values = dict(plan=plan, actor_id=1, generation_id=uuid4(), connection_id=123)
    return RackOptOut.objects.create(**{**values, **changes})


def _receipt(plan, state, attempt, **changes):
    from netbox_hedgehog.models.topology_planning import RackAcceptance

    values = dict(plan=plan, state_id=state.pk, generation_id=uuid4(), attempt=attempt,
                  mode='local', accepted_at=timezone.now(), site_id=1, site_slug='example',
                  device_count=15, interface_count=30, cable_count=22,
                  snapshot_digest='1' * 64, manifest={'version': 1, 'devices': [1]})
    return RackAcceptance.objects.create(**{**values, **changes})


class StorageTests(TestCase):
    def setUp(self):
        assert_test_target(self)
        self.plan = TopologyPlan.objects.create(name='Storage')
        self.other = TopologyPlan.objects.create(name='Other')
        self.state = GenerationState.objects.create(
            plan=self.plan, device_count=0, interface_count=0, cable_count=0,
            snapshot=build_plan_snapshot(self.plan),
        )

    def reject(self, constraint, func, *args, **kwargs):
        with self.assertRaises(IntegrityError) as caught, transaction.atomic():
            func(*args, **kwargs)
        self.assertEqual(caught.exception.__cause__.diag.constraint_name, constraint)

    def test_one_owner_including_uncertain_delivery(self):
        for phase in ('queued', 'running', 'uncertain'):
            with self.subTest(phase=phase), _isolated_edit():
                _attempt(self.plan, status=phase, job_pk=42, queue_id=uuid4())
                self.reject('rack_single_owner', _attempt, self.plan)
                _attempt(self.other)

    def test_terminal_attempt_retained_without_monopolizing_plan(self):
        request_id = uuid4()
        failed = _attempt(self.plan, request_id=request_id, status='failed', finished_at=timezone.now())
        self.reject('rack_request_once', _attempt, self.plan, request_id=request_id)
        next_attempt = _attempt(self.plan)
        self.assertNotEqual(next_attempt.pk, failed.pk)
        failed.refresh_from_db()
        self.assertEqual(failed.status, 'failed')

    def test_job_binding_cannot_be_half_present_or_reused(self):
        for change in ({'job_pk': 2}, {'queue_id': uuid4()}, {'status': 'queued'}, {'status': 'uncertain'}):
            with self.subTest(change=change):
                self.reject('rack_delivery_pair', _attempt, self.plan, **change)
        queued = _attempt(self.plan, job_pk=7, queue_id=uuid4(), status='queued')
        self.reject('rack_job_once', _attempt, self.other, job_pk=7, queue_id=uuid4())
        self.reject('rack_queue_once', _attempt, self.other, job_pk=8, queue_id=queued.queue_id)

    def test_invalid_attempt_rows_are_not_active_slot_escape_hatches(self):
        for change in ({'status': 'unknown'}, {'status': 'succeeded'}, {'finished_at': timezone.now()},
                       {'status': 'failed'}, {'actor_id': 0}, {'version': 2}, {'mode': 'other'},
                       {'design': {}}, {'design': []}, {'design': 'string'}, {'ownership': {}},
                       {'destination': {}}, {'cause_code': 'unsafe message'}):
            with self.subTest(change=change):
                self.reject('rack_attempt_shape', _attempt, self.plan, **change)

    def test_explicit_decision_survives_and_requires_a_bound_base(self):
        choice = _decision(self.plan)
        self.reject('rack_single_decision', _decision, self.plan)
        for change in ({'connection_id': 0}, {'version': 2}, {'invalidated_at': timezone.now() - timedelta(days=1)}):
            with self.subTest(change=change):
                self.reject('rack_decision_shape', _decision, self.other, **change)
        self.reject('rack_opt_out_mode', _attempt, self.plan, mode='local', opt_out=choice,
                    base_generation_id=choice.generation_id)
        self.reject('rack_opt_out_mode', _attempt, self.plan, mode='pooled', opt_out=choice)
        _attempt(self.plan, mode='pooled', opt_out=choice, base_generation_id=choice.generation_id)
        self.assertIsNone(pooled_blocker(self.other))

    def test_no_empty_acceptance_or_duplicate_current_receipt(self):
        done = _attempt(self.plan, status='succeeded', finished_at=timezone.now())
        for change in ({'snapshot_digest': ''}, {'snapshot_digest': 'x' * 64}, {'manifest': {}},
                       {'manifest': []}, {'manifest': {'version': 2}}, {'site_slug': ''},
                       {'device_count': 0}, {'interface_count': 0}, {'cable_count': 0},
                       {'state_id': 0}, {'mode': 'invented'}, {'version': 0}):
            with self.subTest(change=change):
                self.reject('rack_receipt_shape', _receipt, self.plan, self.state, done, **change)
        _receipt(self.plan, self.state, done)
        later = _attempt(self.plan, status='succeeded', finished_at=timezone.now())
        self.reject('rack_current_receipt', _receipt, self.plan, self.state, later, state_id=self.state.pk + 1)

    def test_nonempty_device_array_does_not_certify_physical_identity(self):
        # JSON null is a real array element in PostgreSQL. Even a matching
        # reciprocal ID must not turn this partial manifest into a success.
        done = _attempt(self.plan, status='succeeded', finished_at=timezone.now())
        receipt = _receipt(self.plan, self.state, done, manifest={'version': 1, 'devices': [None]})
        GenerationState.objects.filter(pk=self.state.pk).update(rack_generation_id=receipt.pk)
        receipt.refresh_from_db()
        self.assertEqual(receipt.manifest['devices'], [None])
        self.assertIsNone(self.plan.last_generated_at)
        self.assertEqual(self.state.sync_display_state(), 'snapshot_incomplete')
        self.assertIn('rack-local evidence', pooled_blocker(self.plan))
        from netbox_hedgehog.services.rack_history import check_cleanup
        with _no_writes(self, CommandError):
            check_cleanup(TopologyPlan.objects.filter(pk=self.plan.pk))

    def test_evidence_cannot_be_edited_or_deleted_like_an_ordinary_model(self):
        done = _attempt(self.plan, status='succeeded', finished_at=timezone.now())
        receipt = _receipt(self.plan, self.state, done)
        for row in (receipt, _decision(self.plan), done):
            with self.subTest(model=row._meta.label):
                rows = type(row).objects.filter(pk=row.pk)
                before = rows.values().get()
                for action in (row.delete, rows.delete):
                    with self.assertRaises(ProtectedError), transaction.atomic():
                        action()
                with self.assertRaises(ValidationError):
                    row.save()
                with self.assertRaises(ValidationError):
                    rows.update(plan=self.other)
                self.assertEqual(rows.values().get(), before)

    def test_foreign_receipt_also_protects_referenced_state(self):
        done = _attempt(self.other, status='succeeded', finished_at=timezone.now())
        _receipt(self.other, self.state, done)
        self.assertNotEqual(self.plan.pk, self.other.pk)
        self.assertTrue(self.state.is_dirty())
        # The receipt FK itself can refuse before the signal runs.
        with _no_writes(self, ProtectedError, 'protected foreign keys') as refused:
            self.state.delete()
        self.assertEqual({row.state_id for row in refused.exception.protected_objects}, {self.state.pk})

    def test_opt_out_alone_prevents_fallback_even_if_state_is_gone(self):
        self.state.delete()
        _decision(self.plan)
        self.assertIn('rack-local evidence', pooled_blocker(self.plan))
        self.assertTrue(self.plan.needs_regeneration)
        with _no_writes(self, ProtectedError):
            self.plan.delete()

    def test_marker_free_neighbour_remains_ordinary(self):
        _attempt(self.other)
        self.assertFalse(self.state.is_dirty())
        self.assertIsNone(pooled_blocker(self.plan))
        pk = self.plan.pk
        self.plan.delete()
        self.assertFalse(TopologyPlan.objects.filter(pk=pk).exists())


class StorageBoundaryTests(SafetyChecks, TestCase):
    setUp = lifecycle.RackLocalLifecycleTests.setUp

    @classmethod
    def setUpTestData(cls):
        check = cls()
        assert_test_target(check)
        cls.plan = build_legacy_plan('R2')
        ordinary(check, cls.plan)
        assert_physical(check, cls.plan, local=False)
        cls.state = GenerationState.objects.get(plan=cls.plan)

    def test_unverified_pooled_receipt_never_grants_permission(self):
        from netbox_hedgehog.services.device_generator import DeviceGenerator
        from netbox_hedgehog.services.inventory_export import get_plan_inventory

        stale = DeviceGenerator(self.plan)
        done = _attempt(self.plan, mode='pooled', status='succeeded', finished_at=timezone.now())
        receipt = _receipt(self.plan, self.state, done, mode='pooled')
        GenerationState.objects.filter(pk=self.state.pk).update(rack_generation_id=receipt.generation_id)
        self.assertNotIn('rack_local_v1', self.state.snapshot)
        before = _stored()
        with _observe_writes() as writes:
            for operation in (stale._cleanup_generated_objects, stale.generate_all, lambda: get_plan_inventory(self.plan)):
                with self.subTest(action=operation), self.assertRaisesRegex(ValidationError, 'rack-local evidence'):
                    operation()
        self.assertEqual(writes, [])
        self.assertEqual(before, _stored())
        assert_physical(self, self.plan, local=False)

    def test_dangling_attempt_is_unknown_without_success_time_or_retry(self):
        self.state.delete()
        _attempt(self.plan)
        page = self.client.get(self.plan.get_absolute_url())
        self.assertContains(page, 'Sync unknown')
        self.assertNotContains(page, 'No devices have been generated yet')
        self.assertNotContains(page, 'id="generate-form"')
        self.assertIsNone(self.plan.last_generated_at)

    def test_both_posts_and_rebuild_refuse_attempt_only_history(self):
        _attempt(self.plan, status='failed', finished_at=timezone.now())
        before = _stored()
        with _observe_writes() as writes, self.captureOnCommitCallbacks(execute=False) as callbacks:
            for action in ('generate', 'generate_update'):
                response = self.client.post(lifecycle._url(self.plan, action))
                self.assertRedirects(response, self.plan.get_absolute_url(), fetch_redirect_response=False)
            for command, args in (('rebuild_generation_snapshot', ['--plan', str(self.plan.pk)]),
                                  ('generate_devices', [self.plan.pk, '--preview'])):
                with self.assertRaisesRegex(CommandError, 'rack-local'):
                    call_command(command, *args, stdout=StringIO())
        self.assertEqual(writes, [])
        self.assertEqual(callbacks, [])
        self.assertEqual(_stored(), before)

    def test_active_attempt_blocks_calculation_even_without_state_or_job(self):
        self.state.delete()
        for status in ('queued', 'running', 'uncertain'):
            with self.subTest(status=status), _isolated_edit():
                _attempt(self.plan, status=status, job_pk=5, queue_id=uuid4())
                page = self.client.get(self.plan.get_absolute_url())
                self.assertContains(page, 'id="calculate-design-btn" disabled')
                with _observe_writes() as writes:
                    response = self.client.post(lifecycle._url(self.plan, 'recalculate'), follow=True)
                self.assertContains(response, 'Cannot calculate design')
                self.assertEqual(writes, [])
        _attempt(self.plan, status='failed', finished_at=timezone.now())
        page = self.client.get(self.plan.get_absolute_url())
        self.assertContains(page, 'id="calculate-design-btn">')

    def test_status_export_refuses_without_printing_ordinary_success(self):
        self.plan.custom_field_data.update(managed_by='yaml', yaml_case_id='protected')
        self.plan.save()
        _decision(self.plan)
        output = StringIO()
        with self.assertRaisesRegex(CommandError, 'rack-local'):
            call_command('dump_plan_status', '--case', 'protected', '--dry-run', stdout=output)
        self.assertEqual(output.getvalue(), '')

    def test_missing_job_does_not_erase_delivery_identity_or_invite_retry(self):
        dispatch = self._enqueue(self.plan)
        job = dispatch.keywords['job']
        pk, queue = job.pk, job.job_id
        attempt = _attempt(self.plan, status='queued', job_pk=pk, queue_id=queue)
        job.delete()
        attempt.refresh_from_db()
        state = GenerationState.objects.get(plan=self.plan)
        self.assertIsNone(state.job_id)
        self.assertEqual((attempt.job_pk, attempt.queue_id), (pk, queue))
        self.assertIsNone(self.plan.last_generated_at)
        page = self.client.get(self.plan.get_absolute_url())
        self.assertContains(page, 'Sync unknown')
        self.assertNotContains(page, 'to start a new job')
        with _no_writes(self, CommandError):
            call_command('reset_orphaned_generation_states', '--no-input', stdout=StringIO())

    def test_old_ordinary_handler_cannot_claim_a_protected_attempt(self):
        dispatch = self._enqueue(self.plan)
        job = dispatch.keywords['job']
        _attempt(self.plan, status='queued', job_pk=job.pk, queue_id=job.job_id)
        before = GenerationState.objects.filter(plan=self.plan).values().get()
        handled = self._run_fresh(dispatch)
        self.assertIn(handled.status, ('errored', 'failed'))
        self.assertIn('rack_local_stale', str(handled.error) + str(handled.log_entries))
        self.assertEqual(before, GenerationState.objects.filter(plan=self.plan).values().get())
