"""#827 transition from a generated pooled plan to a rack-constrained draft.

Guard old inventory while no matching local result exists. One transitional
check exercises Calculate and read-only preview before generation becomes available.
"""
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.urls import reverse

from netbox_hedgehog.jobs.device_generation import DeviceGenerationJob
from netbox_hedgehog.models.topology_planning import GenerationState

from . import test_rack_local_lifecycle as lifecycle
from .test_rack_local_authoring import LOCAL, PREFIX, _HiddenInputs, _management
from .test_rack_local_lifecycle import _dispatch, _evidence, _inventory, _rows, _url
from .test_rack_local_safety import SafetyChecks, _observe


class RackDraftTests(SafetyChecks, TestCase):
    setUp = lifecycle.RackLocalLifecycleTests.setUp
    _plan = lifecycle.RackLocalLifecycleTests._plan

    def _choose(self, plan, policy):
        server = plan.server_classes.get()
        row = server.connections.get(connection_id='management')
        url = reverse(PREFIX + 'edit', args=[row.pk])
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        hidden = _HiddenInputs(page)
        self.assertEqual(hidden.actions, [''])
        response = self.client.post(url, {**hidden.values, **_management(server), 'rack_policy': policy})
        self.assertEqual(response.status_code, 302)
        row.refresh_from_db()
        self.assertEqual(row.rack_policy, policy)

    def test_generated_pooled_inventory_cannot_pass_for_the_new_policy(self):
        plan = self._plan('R2', local=False)
        self._calculate(plan, 2)
        self.assertRedirects(self.client.post(_url(plan, 'generate')), plan.get_absolute_url(),
                             fetch_redirect_response=False)
        state = GenerationState.objects.get(plan=plan)
        self.assertEqual((state.status, state.device_count, state.cable_count), ('generated', 14, 20))
        self.assertEqual(state.sync_display_state(), 'in_sync')
        before = _evidence()
        exports = ('export_plan_inventory_json', 'export_interface_connections_csv', 'export_plan_bom')
        actions = ('bom_csv', 'bom_per_device_csv', 'bom_comparison_csv', 'export')
        with TemporaryDirectory() as directory:
            for command in exports:
                output = Path(directory, command)
                call_command(command, plan.pk, output=str(output), stdout=StringIO())
                self.assertGreater(output.stat().st_size, 0)
            output = Path(directory, 'previous-result')
            for action in actions:
                response = self.client.get(_url(plan, action))
                self.assertEqual(response.status_code, 200)
                self.assertIn('attachment', response['Content-Disposition'])
            self._choose(plan, LOCAL)
            changed = GenerationState.objects.get(plan=plan)
            self.assertTrue(changed.is_dirty())
            self.assertNotEqual(changed.sync_display_state(), 'in_sync')
            self.assertEqual(_evidence(), before)
            for command in (*exports, 'export_wiring_yaml'):
                with self.subTest(command=command):
                    output.write_bytes(b'previous')
                    with self.assertRaisesRegex(CommandError, '(?i)rack'):
                        call_command(command, plan.pk, output=str(output), stdout=StringIO())
                    self.assertEqual(output.read_bytes(), b'previous')
            for action in actions:
                with self.subTest(action=action):
                    response = self.client.get(_url(plan, action))
                    self.assertEqual(response.status_code, 400)
                    self.assertNotIn('Content-Disposition', response)
            self.assertEqual(_evidence(), before)
            self._choose(plan, '')
            # Only the policy changed since the original pooled generation.
            self.assertEqual(GenerationState.objects.get(plan=plan).sync_display_state(), 'in_sync')
            self.assertEqual(_evidence(), before)

    def test_calculate_and_preview_never_submit_to_the_pooled_allocator(self):
        # Transitional S2 behavior. Supersede with the already frozen positive
        # generation contracts when a local allocator is admitted.
        plan = self._plan('R2', local=True)
        detail = self.client.get(plan.get_absolute_url())
        self.assertContains(detail, 'id="calculate-design-form"')
        self.assertContains(detail, 'Preview rack placement')
        with self.captureOnCommitCallbacks(execute=False) as callbacks, _observe('__init__') as writer:
            self._calculate(plan, 3)
        writer.assert_not_called()
        self.assertEqual(_dispatch(callbacks), [])
        before = _evidence()
        for url in (plan.get_absolute_url(), _url(plan, 'generate')):
            detail = self.client.get(url)
            self.assertContains(detail, 'one management switch per occupied rack')
            self.assertNotContains(detail, 'id="generate-form"')
        self.assertEqual(_evidence(), before)
        for action in ('generate', 'generate_update'):
            with self.subTest(action=action):
                with self.captureOnCommitCallbacks(execute=False) as callbacks, _observe('__init__') as writer:
                    response = self.client.post(_url(plan, action))
                writer.assert_not_called()
                self.assertRedirects(response, plan.get_absolute_url(), fetch_redirect_response=False)
                self.assertEqual(_evidence(), before)
                self.assertEqual(_dispatch(callbacks), [])

    def _drift(self, *, superseded):
        self.plan = self._plan('R2', local=False)
        dispatch = self._enqueue(self.plan)
        row = self.plan.server_classes.get().connections.get(connection_id='management')
        # Simulate external drift while the web editor is locked.
        self.assertEqual(type(row).objects.filter(pk=row.pk, rack_policy='').update(rack_policy=LOCAL), 1)
        row.refresh_from_db()
        self.assertEqual(row.rack_policy, LOCAL)
        row.full_clean()
        if superseded:
            newer = DeviceGenerationJob.enqueue(name='replacement', user=self.user, plan_id=self.plan.pk)
            self.assertEqual(GenerationState.objects.filter(
                plan=self.plan, job_id=dispatch.keywords['job'].pk,
            ).update(job=newer), 1)
        before = _inventory(), _rows(GenerationState)
        with _observe('__init__') as writer:
            job = self._run_fresh(dispatch)
        self.assertIn(job.status, ('errored', 'failed'))
        self.assertIn('rack_local_stale', str(job.error) + str(job.log_entries))
        writer.assert_not_called()
        if not superseded:
            own, = [r for r in before[1]['GenerationState'] if r['plan_id'] == self.plan.pk]
            self.assertEqual((own['job_id'], own['status']), (job.pk, 'queued'))
            own['status'] = 'failed'
        self.assertEqual((_inventory(), _rows(GenerationState)), before)

    def test_fresh_job_marks_its_own_attempt_failed_on_drift(self):
        self._drift(superseded=False)

    def test_late_job_cannot_claim_a_newer_attempt_on_drift(self):
        self._drift(superseded=True)
