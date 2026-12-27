"""#827 refusal must precede defaults, calculation writes and snapshot replacement."""
from io import StringIO

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import transaction
from django.test import TestCase

from dcim.models import CableTermination, DeviceRole, RackReservation, Site

from netbox_hedgehog.models.topology_planning import GenerationState, TopologyPlan
from netbox_hedgehog.services.device_generator import DeviceGenerator
from netbox_hedgehog.utils.topology_calculations import update_plan_calculations

from . import test_rack_local_drafts as drafts
from . import test_rack_local_lifecycle as lifecycle
from .test_rack_local_authoring import LOCAL as POLICY
from .test_rack_local_boundaries import _observe_writes, _state
from .test_rack_local_lifecycle import _dispatch, _rows
from .test_rack_local_safety import _observe


def _stored():
    return {**_state(), **_rows(CableTermination, DeviceRole, RackReservation)}


class CommandBoundaryTests(TestCase):
    setUp = lifecycle.RackLocalLifecycleTests.setUp
    _plan = lifecycle.RackLocalLifecycleTests._plan
    _choose = drafts.RackDraftTests._choose

    def _refusal(self, operation, *, command=True, plan=None):
        before = _stored()
        error = None
        with self.captureOnCommitCallbacks(execute=False) as callbacks, _observe_writes() as writes, \
                _observe('_cleanup_generated_objects') as cleanup:
            try:
                operation()
            except (CommandError, ValidationError) as exc:
                error = exc
        after = _stored()
        changed = sorted(k for k in before if before[k] != after[k])
        # Report independent symptoms together, even if a late guard did fire.
        evidence = dict(changed=changed, writes=writes, cleanup=cleanup.call_count,
                        dispatch=len(_dispatch(callbacks)), refusal=repr(error))
        if plan is not None:
            state = GenerationState.objects.get(plan=plan)
            evidence.update(dirty=state.is_dirty(), display=state.sync_display_state())
            self.assertTrue(evidence['dirty'] and evidence['display'] != 'in_sync', evidence)
        self.assertEqual((changed, writes, cleanup.call_count, _dispatch(callbacks)), ([], [], 0, []), evidence)
        self.assertIsInstance(error, CommandError if command else ValidationError)
        # A calculation error (e.g. rack_local_capacity) must never count
        # as the intended refusal. The CLI must translate to CommandError.
        if plan is None:
            self.assertIn('This draft requires one management switch per occupied rack.', str(error))
            self.assertIn('Rack-local generation and exports are unavailable.', str(error))
        else:
            self.assertRegex(str(error), r'(?i)rack[- ]local')
            self.assertRegex(str(error), r'(?i)rebuild|snapshot')
        if not command:
            self.assertEqual(error.code, 'rack_local_unsupported')

    def _generate(self, *, preview, site=None):
        plan = self._plan('R2', local=True)
        # Establish real feasibility, then undo that successful calculation
        # before measuring the command and any transient writes it attempts.
        with transaction.atomic():
            result = update_plan_calculations(plan)
            self.assertEqual(result['errors'], [])
            self.assertEqual(result['summary']['l']['effective'], 3)
            self.assertEqual(plan.switch_classes.get(switch_class_id='l').calculated_quantity, 3)
            transaction.set_rollback(True)
        self.assertFalse(plan.switch_classes.exclude(calculated_quantity=None).exists())
        self.assertFalse(Site.objects.filter(slug=site or 'hedgehog').exists())
        self._refusal(lambda: call_command('generate_devices', plan.pk, preview=preview,
                                           site=site, stdout=StringIO()))

    def test_preview_with_new_site(self):
        self._generate(preview=True, site='preview-827')

    def test_generate_with_new_site(self):
        self._generate(preview=False, site='generate-827')

    def test_preview_with_default_site(self):
        self._generate(preview=True)

    def test_generate_with_default_site(self):
        self._generate(preview=False)

    def test_constructor_before_defaults(self):
        plan = self._plan('R2', local=True)
        self._refusal(lambda: DeviceGenerator(plan), command=False)

    def test_existing_generator_rechecks_intent(self):
        plan = self._plan('R2', local=False)
        writer = DeviceGenerator(plan)
        self._choose(plan, POLICY)
        self._refusal(writer.generate_all, command=False)

    def _pooled(self):
        plan = self._plan('R2', local=False)
        call_command('generate_devices', plan.pk, stdout=StringIO())
        state = GenerationState.objects.get(plan=plan)
        self.assertEqual((state.status, state.device_count, state.cable_count), ('generated', 14, 20))
        self.assertEqual(state.sync_display_state(), 'in_sync')
        return plan, state

    def test_ordinary_preview_generation_and_rebuild(self):
        plan, state = self._pooled()
        output = StringIO()
        call_command('generate_devices', plan.pk, preview=True, stdout=output)
        self.assertIn('Devices: 14', output.getvalue())
        original = state.snapshot
        self.assertTrue(original)
        GenerationState.objects.filter(pk=state.pk).update(snapshot={})
        call_command('rebuild_generation_snapshot', '--plan', str(plan.pk), '--only-empty', stdout=StringIO())
        state.refresh_from_db()
        self.assertEqual(state.snapshot, original)
        self.assertEqual(state.sync_display_state(), 'in_sync')

    def _rebuild(self, *, batch=False, empty=False):
        if batch:
            # An ordinary empty state is eligible too. Checking just the local
            # row would miss a partial batch update before the command aborts.
            GenerationState.objects.create(plan=TopologyPlan.objects.create(name='other-827'),
                                           device_count=0, interface_count=0, cable_count=0, snapshot={})
        plan, state = self._pooled()
        self._choose(plan, POLICY)
        if empty:
            GenerationState.objects.filter(pk=state.pk).update(snapshot={})
        state.refresh_from_db()
        self.assertTrue(state.is_dirty())
        args = [] if batch else ['--plan', str(plan.pk)]
        if empty:
            args.append('--only-empty')
        self._refusal(lambda: call_command('rebuild_generation_snapshot', *args, stdout=StringIO()), plan=plan)

    def test_rebuild_cannot_certify_a_changed_draft(self):
        self._rebuild()

    def test_rebuild_checks_the_whole_batch_before_writing(self):
        self._rebuild(batch=True)

    def test_single_only_empty_refuses_draft(self):
        self._rebuild(empty=True)

    def test_only_empty_cannot_certify_a_draft_either(self):
        self._rebuild(batch=True, empty=True)
