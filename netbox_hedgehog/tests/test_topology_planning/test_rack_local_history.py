"""#827 history retention. Real pooled inventory, synthetic markers, rollback only."""
import re
from contextlib import contextmanager
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import yaml
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.db.models.deletion import ProtectedError
from django.test import TestCase
from django.urls import reverse

from netbox_hedgehog.choices import GenerationStatusChoices
from netbox_hedgehog.management.commands.setup_case_128gpu_odd_ports import PLAN_NAME
from netbox_hedgehog.models.topology_planning import GenerationState, PlanServerConnection, TopologyPlan
from netbox_hedgehog.test_cases import runner
from netbox_hedgehog.test_cases.exceptions import TestCaseValidationError
from netbox_hedgehog.test_cases.ingest import apply_case

from . import test_rack_local_drafts as drafts
from . import test_rack_local_lifecycle as lifecycle
from .rack_local_fixture import build_legacy_plan
from .test_rack_local_authoring import LOCAL, PREFIX
from .test_rack_local_boundaries import _document, _observe_writes, _state
from .test_rack_local_recovery import DRAFT, RESULT, _stored
from .test_rack_local_transaction import _isolated_edit
from .test_rack_local_transaction_inventory import assert_physical, assert_test_target, ordinary


@contextmanager
def _no_writes(test, error, pattern='rack-local history'):
    """Stop even the first mutation in a negative case, including inside a savepoint."""
    assert_test_target(test)
    before = _stored()

    def tripwire(execute, sql, params, many, context):
        if re.match(r'^\s*(INSERT|UPDATE|DELETE|TRUNCATE)\b', sql, re.I):
            test.fail(f'Unexpected write before refusal {sql[:100]}')
        return execute(sql, params, many, context)

    with test.assertRaisesRegex(error, pattern) as refused, transaction.atomic(), connection.execute_wrapper(tripwire):
        yield refused
    test.assertEqual(_stored(), before)


class HistoryTests(TestCase):
    setUp = lifecycle.RackLocalLifecycleTests.setUp
    _choose = drafts.RackDraftTests._choose

    @classmethod
    def setUpTestData(cls):
        check = cls()
        assert_test_target(check)
        cls.plan = build_legacy_plan('R2')
        ordinary(check, cls.plan)
        assert_physical(check, cls.plan, local=False)
        cls.state = GenerationState.objects.get(plan=cls.plan)
        cls.management = cls.plan.server_classes.get().connections.get(connection_id='management')
        cls.other = TopologyPlan.objects.create(name='Unrelated plan')
        cls.control = GenerationState.objects.create(
            plan=cls.other, snapshot={}, device_count=0, interface_count=0, cable_count=0,
        )

    def _mark(self, marker=RESULT):
        state = GenerationState.objects.filter(pk=self.state.pk)
        self.assertEqual(state.update(snapshot={**self.state.snapshot, marker: None}), 1)
        self.assertIn(marker, state.get().snapshot)
        self.assertNotIn(marker, self.state.snapshot)  # Keep stale caller instances.

    def test_plan_preflight_before_removing_connections(self):
        self._mark()
        with _no_writes(self, ProtectedError):
            self.plan.delete()

    def test_active_plan_without_generation_history(self):
        self.state.delete()
        self._choose(self.plan, LOCAL)
        with _no_writes(self, ProtectedError):
            self.plan.delete()

    def test_collector_cannot_bypass_the_choice_on_a_stale_instance(self):
        from django.db.models.deletion import Collector

        collector = Collector(using=connection.alias)
        collector.collect([self.management])
        self._choose(self.plan, LOCAL)
        with _no_writes(self, ProtectedError):
            collector.delete()

    def test_stale_connection_cannot_erase_live_choice(self):
        self._choose(self.plan, LOCAL)
        self.assertEqual(self.management.rack_policy, '')
        with _no_writes(self, ProtectedError):
            self.management.delete()

    def test_mixed_connection_queryset_cannot_opt_out(self):
        self._choose(self.plan, LOCAL)
        rows = PlanServerConnection.objects.filter(server_class__plan=self.plan)
        self.assertGreater(rows.count(), 1)
        with _no_writes(self, ProtectedError):
            rows.delete()

    def test_parent_cannot_cascade_away_management_choice(self):
        self._choose(self.plan, LOCAL)
        parent = self.plan.server_classes.get()
        self.assertTrue(parent.connections.filter(rack_policy='').exists())
        self.assertTrue(parent.connections.filter(rack_policy=LOCAL).exists())
        # The NIC's existing PROTECT fires during collection, before pre_delete.
        # Check that it actually protects the management row.
        with _no_writes(self, ProtectedError, pattern='protected foreign keys') as refused:
            parent.delete()
        self.assertIn(self.management, refused.exception.protected_objects)

    def test_active_choice_protects_prior_pooled_state(self):
        self._choose(self.plan, LOCAL)
        with _no_writes(self, ProtectedError):
            self.state.delete()

    def test_bulk_plan_cascade_without_connections(self):
        self.control.snapshot = {DRAFT: []}
        self.control.save()
        blank = TopologyPlan.objects.create(name='Clean neighbour')
        with _no_writes(self, ProtectedError):
            TopologyPlan.objects.filter(pk__in=[blank.pk, self.other.pk]).delete()

    def test_marked_state_on_stale_instance(self):
        self._mark(DRAFT)
        with _no_writes(self, ProtectedError):
            self.state.delete()

    def test_bulk_state_after_explicit_opt_out(self):
        self._choose(self.plan, LOCAL)
        self._mark()
        self._choose(self.plan, '')
        with _no_writes(self, ProtectedError):
            GenerationState.objects.filter(pk__in=[self.state.pk, self.control.pk]).delete()

    def test_delete_post_preserves_active_connection_and_plan(self):
        self._choose(self.plan, LOCAL)
        self.control.snapshot = {RESULT: False}
        self.control.save()
        for url in (reverse(PREFIX + 'delete', args=[self.management.pk]), lifecycle._url(self.other, 'delete')):
            with self.subTest(url=url), _isolated_edit():
                before = _stored()
                response = self.client.post(url, {'confirm': 'true'})
                self.assertEqual(response.status_code, 302)
                self.assertEqual(_stored(), before)
                self.assertTrue(any('rack-local' in str(m).lower() for m in response.wsgi_request._messages))

    def test_ordinary_delete_and_explicit_blank_still_work(self):
        self._mark()
        other_pk = self.other.pk
        self.other.delete()
        self.assertFalse(TopologyPlan.objects.filter(pk=other_pk).exists())
        self.assertFalse(GenerationState.objects.filter(pk=self.control.pk).exists())
        self._choose(self.plan, LOCAL)
        self._choose(self.plan, '')
        self.management.delete()
        self.assertIn(RESULT, GenerationState.objects.get(plan=self.plan).snapshot)

    def test_late_collector_error_rolls_back_connection_removal(self):
        before = _stored()
        with patch('netbox.models.deletion.DeleteMixin.delete', side_effect=RuntimeError('collector fault')), \
                _observe_writes() as writes, self.assertRaisesRegex(RuntimeError, 'collector fault'):
            self.plan.delete()
        self.assertTrue(any('DELETE' in sql and 'planserverconnection' in sql for sql in writes))
        self.assertEqual(_stored(), before)

    def test_case_overwrite_both_versions_and_all_modes(self):
        self.plan.custom_field_data = {'managed_by': 'yaml', 'yaml_case_id': 'rack_827'}
        self.plan.save()
        self._mark(DRAFT)
        for version in (1, 2):
            for mode in ({}, {'prune': True}, {'clean': True}):
                with self.subTest(version=version, mode=mode), _no_writes(self, TestCaseValidationError):
                    apply_case(_document(version), **mode)

    def test_later_protected_case_stops_batch_before_first_write(self):
        self.plan.custom_field_data = {'managed_by': 'yaml', 'yaml_case_id': 'rack_827'}
        self.plan.save()
        self._mark()
        with TemporaryDirectory() as root:
            for case_id in ('first', 'rack_827'):
                doc = _document(1)
                doc['meta']['case_id'] = case_id
                Path(root, case_id + '.yaml').write_text(yaml.safe_dump(doc))
            with _no_writes(self, TestCaseValidationError):
                runner.apply_all_cases(root=root)

    def _command(self, command, *args, pattern='rack-local history'):
        with _no_writes(self, CommandError, pattern):
            call_command(command, *args, stdout=StringIO())

    def test_scoped_and_global_reset_protect_generated_inventory(self):
        self._mark()
        for args in (['--plan', str(self.plan.pk)], []):
            with self.subTest(args=args):
                self._command('reset_diet_data', '--no-input', *args)
        assert_physical(self, self.plan, local=False)

    def test_orphan_batch_does_not_rewrite_marked_or_ordinary_row(self):
        self._mark()
        GenerationState.objects.filter(pk__in=[self.control.pk, self.state.pk]).update(
            status=GenerationStatusChoices.QUEUED)
        self._command('reset_orphaned_generation_states', '--no-input')

    def test_orphan_reset_is_scoped_to_the_selected_ordinary_plan(self):
        self._mark()
        GenerationState.objects.filter(pk__in=[self.control.pk, self.state.pk]).update(
            status=GenerationStatusChoices.QUEUED)
        before = GenerationState.objects.filter(pk=self.state.pk).values().get()
        call_command('reset_orphaned_generation_states', '--plan', str(self.other.pk),
                     '--no-input', stdout=StringIO())
        self.control.refresh_from_db()
        self.assertEqual(self.control.status, GenerationStatusChoices.FAILED)
        self.assertEqual(GenerationState.objects.filter(pk=self.state.pk).values().get(), before)

    def test_zero_plan_never_widens_to_global(self):
        GenerationState.objects.filter(pk=self.control.pk).update(status=GenerationStatusChoices.QUEUED)
        for command in ('reset_orphaned_generation_states', 'reset_diet_data'):
            with self.subTest(command=command):
                self._command(command, '--plan', '0', '--no-input', pattern='[Pp]lan')

    def test_ux_cleanup_checks_before_inventory_or_metadata_write(self):
        self.plan.name = 'UX Test Plan protected'
        self.plan.save()
        self._mark()
        self._command('setup_ux_test_data', '--clean')

    def test_odd_ports_cleanup_checks_prior_inventory(self):
        self.plan.name = PLAN_NAME
        self.plan.save()
        self._mark()
        self._command('setup_case_128gpu_odd_ports', '--clean')

    def test_shared_type_cleanup_is_not_plan_scoped(self):
        self._mark()
        self._command('reset_diet_data', '--plan', str(self.other.pk), '--include-device-types', '--no-input')
        self._command('seed_diet_device_types', '--clean')

    def test_odd_ports_clean_checks_renamed_yaml_owner_before_named_plan(self):
        self.other.name = PLAN_NAME
        self.other.save()
        self.plan.custom_field_data = {'managed_by': 'yaml', 'yaml_case_id': 'ux_case_128gpu_odd_ports'}
        self.plan.save()
        self._mark()
        self._command('setup_case_128gpu_odd_ports', '--clean')

    def test_reference_cleanup_checks_all_affected_switch_classes(self):
        self._mark()
        switch = self.plan.switch_classes.get(switch_class_id='l').device_type_extension.device_type
        switch.slug = 'ds3000'
        switch.save()
        self._command('load_diet_reference_data')


class CasePreviewTests(TestCase):
    def test_late_ordinary_ownership_conflict_rolls_back_first_case(self):
        assert_test_target(self)
        build_legacy_plan('R2')
        with TemporaryDirectory() as root:
            # Two different owners want the same name. The first can only
            # conflict with the second after its own plan has been inserted.
            for case_id in ('first', 'second'):
                doc = _document(1)
                doc['meta']['case_id'] = case_id
                Path(root, case_id + '.yaml').write_text(yaml.safe_dump(doc))
            before = _state()
            with _observe_writes() as writes, self.assertRaisesRegex(TestCaseValidationError, 'ownership_conflict'):
                runner.apply_all_cases(root=root, reference_mode='require')
            self.assertTrue(any('INSERT' in sql and 'topologyplan' in sql for sql in writes))
            self.assertEqual(_state(), before)

    def test_preview_retains_existing_plan_state_and_reference_rows(self):
        assert_test_target(self)
        build_legacy_plan('R2')
        with TemporaryDirectory() as root, patch(
                'netbox_hedgehog.test_cases.loader.default_cases_root', return_value=Path(root)):
            doc = _document(1)
            path = Path(root, 'rack_827.yaml')
            path.write_text(yaml.safe_dump(doc))
            plan = runner.apply_case_id('rack_827', reference_mode='require')
            GenerationState.objects.create(plan=plan, snapshot={}, device_count=0, interface_count=0, cable_count=0)
            doc['plan']['description'] = 'preview only'
            path.write_text(yaml.safe_dump(doc))
            for args in (['--case', 'rack_827'], ['--all']):
                with self.subTest(args=args), _isolated_edit():
                    before = _state()
                    with _observe_writes() as writes:
                        call_command('apply_diet_test_case', '--dry-run', '--require-reference', *args, stdout=StringIO())
                    self.assertTrue(any('UPDATE' in sql and 'topologyplan' in sql for sql in writes))
                    self.assertEqual(_state(), before)
