"""#827 refusal must precede defaults, calculation writes and snapshot replacement."""
from io import StringIO
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import transaction
from django.test import TestCase

from dcim.models import Cable, CableTermination, Device, DeviceRole, RackReservation, Site

from netbox_hedgehog.management.commands import generate_devices as generate
from netbox_hedgehog.management.commands import rebuild_generation_snapshot as rebuild
from netbox_hedgehog.models.topology_planning import GenerationState, TopologyPlan
from netbox_hedgehog.services.device_generator import DeviceGenerator
from netbox_hedgehog.utils.snapshot_builder import build_plan_snapshot
from netbox_hedgehog.utils.topology_calculations import update_plan_calculations

from . import test_rack_local_drafts as drafts
from . import test_rack_local_lifecycle as lifecycle
from .rack_local_fixture import build_legacy_plan
from .test_rack_local_authoring import LOCAL as POLICY, _copy_to, _second_draft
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


class SelectedCommandTests(TestCase):
    """#827 comment 8117028906. Two real pooled results in separate sites."""
    setUp = lifecycle.RackLocalLifecycleTests.setUp
    _choose = drafts.RackDraftTests._choose

    @classmethod
    def setUpTestData(cls):
        first = build_legacy_plan('R2')
        second = _second_draft(first)
        _copy_to(first.server_classes.get().connections.get(connection_id='management'),
                 server_class=second, nic=second.nics.get(nic_id='mgmt'),
                 target_zone=second.plan.switch_classes.get(switch_class_id='l').port_zones.get(zone_type='oob'))
        cls.first, cls.second = first, second.plan
        for plan, slug in [(first, 'first-827'), (second.plan, 'second-827')]:
            call_command('generate_devices', plan.pk, site=slug, stdout=StringIO())
            state = GenerationState.objects.get(plan=plan)
            if (state.status, state.device_count, state.cable_count) != ('generated', 14, 20) or state.is_dirty():
                raise AssertionError(f'Pooled fixture was not generated for {plan.pk}')

    def _set_snapshot(self, plan, value):
        self.assertEqual(GenerationState.objects.filter(plan=plan).update(snapshot=value), 1)

    def _unchanged_error(self, name, *args, reason):
        before = _stored()
        output = StringIO()
        with self.captureOnCommitCallbacks(execute=False) as callbacks, _observe_writes() as writes, \
                _observe('_cleanup_generated_objects') as cleanup:
            with self.assertRaisesRegex(CommandError, reason) as refusal:
                call_command(name, *args, stdout=output)
        self.assertNotEqual(refusal.exception.returncode, 0)
        self.assertEqual(output.getvalue(), '')
        self.assertEqual(writes, [])
        cleanup.assert_not_called()
        self.assertEqual(_dispatch(callbacks), [])
        self.assertEqual(_stored(), before)
        return str(refusal.exception)

    def _deny_both(self, plan, *, historical=False):
        message = self._unchanged_error('rebuild_generation_snapshot', '--plan', str(plan.pk),
                                        reason=r'(?i)rack[- ]local')
        self.assertRegex(message, rf'\b{plan.pk}\b')
        self.assertRegex(message, r'(?i)rebuild|snapshot')
        reason = r'(?i)stored rack-local' if historical else 'Rack-local generation and exports are unavailable'
        self._unchanged_error('generate_devices', plan.pk, '--preview', reason=reason)
        self._unchanged_error('generate_devices', plan.pk, reason=reason)

    def test_existing_site_after_edit_and_repeat(self):
        self._choose(self.first, POLICY)
        self.assertTrue(Site.objects.filter(slug='first-827').exists())
        self.assertTrue(GenerationState.objects.get(plan=self.first).is_dirty())
        self.assertEqual(self.first.switch_classes.get(switch_class_id='l').calculated_quantity, 2)
        with patch.object(generate, 'update_plan_calculations', wraps=update_plan_calculations) as calc, \
                _observe('__init__') as writer:
            for flags in [('--preview',), ()]:
                for attempt in range(2):
                    with self.subTest(flags=flags, attempt=attempt), transaction.atomic():
                        message = self._unchanged_error('generate_devices', self.first.pk, '--site', 'first-827',
                                                        *flags, reason='Rack-local generation')
                        self.assertIn('Preview rack placement', message)
                        calc.assert_not_called()
                        writer.assert_not_called()

    def test_real_cli_exit_and_diagnostic(self):
        self._choose(self.first, POLICY)
        for module, name, args, cause in [
            (generate, 'generate_devices', [str(self.first.pk), '--preview'], 'Rack-local generation'),
            (rebuild, 'rebuild_generation_snapshot', ['--plan', str(self.first.pk)], 'rack-local'),
        ]:
            with self.subTest(name=name), transaction.atomic():
                out, err = StringIO(), StringIO()
                # Exercise Django's parser, dispatch and exit handling in process.
                # Only suppress closing the outer TestCase connection on exit.
                with patch('django.core.management.base.connections.close_all'), _observe_writes() as writes:
                    with self.assertRaises(SystemExit) as exit_code:
                        module.Command(stdout=out, stderr=err).run_from_argv(['manage.py', name, *args])
                self.assertEqual(exit_code.exception.code, 1)
                self.assertIn('CommandError:', err.getvalue())
                self.assertIn(cause.lower(), err.getvalue().lower())
                self.assertEqual((writes, out.getvalue()), ([], ''))

    def test_custom_site_and_marker_free_opt_out_with_local_neighbor(self):
        self._choose(self.second, POLICY)
        other = GenerationState.objects.filter(plan=self.second)
        before = other.values().get()
        self._choose(self.first, POLICY)
        self._choose(self.first, '')
        self.assertFalse(GenerationState.objects.get(plan=self.first).is_dirty())
        call_command('generate_devices', self.first.pk, '--site', 'first-827', stdout=StringIO())
        devices = Device.objects.filter(custom_field_data__hedgehog_plan_id=str(self.first.pk))
        self.assertEqual(list(devices.values_list('site__slug', flat=True)), ['first-827'] * 14)
        self.assertEqual(Cable.objects.filter(custom_field_data__hedgehog_plan_id=str(self.first.pk)).count(), 20)
        self.assertEqual(other.values().get(), before)
        self.assertTrue(other.get().is_dirty())

    def test_rebuild_only_selected_ids_and_zero_matches(self):
        self._choose(self.second, POLICY)
        state = GenerationState.objects.get(plan=self.first)
        for flags in [('--plan', str(self.first.pk)), ()]:
            with self.subTest(flags=flags):
                self._set_snapshot(self.first, {})
                expected = _stored()
                row, = [r for r in expected['GenerationState'] if r['id'] == state.pk]
                row['snapshot'] = state.snapshot
                output = StringIO()
                call_command('rebuild_generation_snapshot', *flags, '--only-empty', stdout=output)
                self.assertIn('Rebuilt 1 snapshot(s)', output.getvalue())
                self.assertEqual(_stored(), expected)
                self.assertFalse(GenerationState.objects.get(plan=self.first).is_dirty())
                self.assertTrue(GenerationState.objects.get(plan=self.second).is_dirty())
        for flags in [('--plan', str(self.second.pk)), ()]:
            output = StringIO()
            with _observe_writes() as writes:
                call_command('rebuild_generation_snapshot', *flags, '--only-empty', stdout=output)
            self.assertEqual(writes, [])
            self.assertIn('Rebuilt 0 snapshot(s)', output.getvalue())

    def test_mixed_selection_refuses_before_build_in_either_order(self):
        self.assertLess(self.first.pk, self.second.pk)
        for draft in (self.first, self.second):
            with self.subTest(draft=draft.pk), transaction.atomic():
                self._choose(draft, POLICY)
                self._set_snapshot(self.first, {})
                self._set_snapshot(self.second, {})
                with patch.object(rebuild, 'build_plan_snapshot', wraps=build_plan_snapshot) as build:
                    message = self._unchanged_error('rebuild_generation_snapshot', '--only-empty',
                                                    reason=r'(?i)rack[- ]local')
                build.assert_not_called()
                self.assertRegex(message, rf'\b{draft.pk}\b')
                transaction.set_rollback(True)

    def test_explicit_missing_or_zero_never_expands_to_all(self):
        self._set_snapshot(self.first, {})
        empty = TopologyPlan.objects.create(name='no-state-827')
        for pk in (0, -1, empty.pk, empty.pk + 10000):
            with self.subTest(pk=pk), transaction.atomic():
                self._unchanged_error('rebuild_generation_snapshot', '--plan', str(pk), '--only-empty',
                                      reason=r'(?i)plan')

    def test_unknown_nonblank_policy(self):
        row = self.first.server_classes.get().connections.filter(connection_id='management')
        self.assertEqual(row.update(rack_policy='unknown-827'), 1)
        self._deny_both(self.first)

    def test_saved_draft_stays_unverified_even_after_explicit_opt_out(self):
        self._choose(self.first, POLICY)
        candidate = build_plan_snapshot(self.first)
        self.assertTrue(candidate['rack_policy_drafts'])
        self._set_snapshot(self.first, candidate)
        state = GenerationState.objects.get(plan=self.first)
        # Equal draft dictionaries cannot certify the previous pooled result.
        self.assertEqual((state.is_dirty(), state.sync_display_state()), (True, 'snapshot_incomplete'))
        self._deny_both(self.first)
        self._choose(self.first, '')
        self._deny_both(self.first, historical=True)

    def test_empty_local_result_marker_after_connection_removal(self):
        self._choose(self.first, POLICY)
        self._choose(self.first, '')
        self.first.server_classes.get().connections.get(connection_id='management').delete()
        state = GenerationState.objects.get(plan=self.first)
        self._set_snapshot(self.first, {**state.snapshot, 'rack_local_v1': {}})
        self._deny_both(self.first, historical=True)

    def test_staged_candidate_is_checked_before_any_save(self):
        def changed(plan):
            value = build_plan_snapshot(plan)
            if plan.pk == self.second.pk:
                value['rack_policy_drafts'] = []
            return value

        with patch.object(rebuild, 'build_plan_snapshot', side_effect=changed) as build:
            message = self._unchanged_error('rebuild_generation_snapshot', reason=r'(?i)rack[- ]local')
        self.assertEqual([c.args[0].pk for c in build.call_args_list], [self.first.pk, self.second.pk])
        self.assertRegex(message, rf'\b{self.second.pk}\b')

    def test_second_save_fault_rolls_back_first_and_retry_succeeds(self):
        original = _stored()
        for plan in (self.first, self.second):
            self._set_snapshot(plan, {})
        before = _stored()
        saved = []
        save = GenerationState.save
        failure = RuntimeError('injected second save failure')

        def interrupt(state, *args, **kwargs):
            if saved:
                self.assertEqual(state.plan_id, self.second.pk)
                self.assertTrue(GenerationState.objects.get(plan=self.first).snapshot)
                raise failure
            save(state, *args, **kwargs)
            saved.append(state.plan_id)

        output = StringIO()
        with patch.object(GenerationState, 'save', interrupt), self.assertRaises(RuntimeError) as raised:
            call_command('rebuild_generation_snapshot', stdout=output)
        self.assertIs(raised.exception, failure)
        self.assertEqual(saved, [self.first.pk])
        self.assertEqual(_stored(), before)
        self.assertEqual(output.getvalue(), '')
        call_command('rebuild_generation_snapshot', stdout=output)
        self.assertIn('Rebuilt 2 snapshot(s)', output.getvalue())
        self.assertEqual(_stored(), original)
