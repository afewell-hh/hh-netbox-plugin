"""DIET-827 generation and delivery boundaries, issue comments 8109524527 and 8109595266.

The queue observer captures the real on-commit dispatch. Running its NetBox
handler in this transaction proves neither Redis delivery nor worker isolation.
"""
import logging
import tempfile
from functools import partial
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

from django.contrib.auth import get_user_model
from django.contrib.messages import ERROR, get_messages
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.urls import reverse
from django.utils.html import escape

from core.models import Job
from dcim.models import Cable, Device, Interface, Module, ModuleBay, Rack, Site
from extras.models import Tag

from netbox_hedgehog.jobs.device_generation import DeviceGenerationJob
from netbox_hedgehog.models.topology_planning import GenerationState, PlanLocalityRange, PlanSwitchClass
from netbox_hedgehog.services.device_generator import DeviceGenerator
from netbox_hedgehog.utils.topology_calculations import update_plan_calculations

from .rack_local_fixture import build_legacy_plan
from .test_rack_local_authoring import LOCAL, PREFIX, _HiddenInputs, _management
from .test_rack_local_contract import (
    FRONTEND, LEGACY, LOCAL as LOCAL_EDGES, MGMT_UPLINKS, PhysicalChecks, _export, _inventory_edges, _yaml_edges,
)


def _rows(*models):
    return {model.__name__: list(model.objects.order_by('pk').values()) for model in models}


def _inventory():
    return _rows(Device, Rack, Site, Tag, Cable, Interface, Module, ModuleBay, PlanLocalityRange)


def _evidence():
    return {**_inventory(), **_rows(PlanSwitchClass, GenerationState, Job)}


def _files(directory):
    return {str(p.relative_to(directory)): p.read_bytes() for p in directory.rglob('*') if p.is_file()}


def _wiring(plan, path, **options):
    call_command('export_wiring_yaml', plan.pk, output=str(path), stdout=StringIO(), **options)


def _url(plan, action):
    return reverse('plugins:netbox_hedgehog:topologyplan_' + action, args=[plan.pk])


def _dispatch(callbacks):
    return [cb for cb in callbacks if isinstance(cb, partial) and cb.args and cb.args[0] == DeviceGenerationJob.handle]


class RackLocalLifecycleTests(PhysicalChecks, TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='lifecycle-827', is_superuser=True, is_staff=True)
        self.client.force_login(self.user)

    def _plan(self, case, *, local):
        plan = build_legacy_plan(case, omit_management=True)
        server = plan.server_classes.get()
        path = reverse(PREFIX + 'add') + f'?server_class={server.pk}'
        page = self.client.get(path)
        self.assertEqual(page.status_code, 200)
        hidden = _HiddenInputs(page)
        self.assertEqual(hidden.actions, [''])
        self.assertIn('csrfmiddlewaretoken', hidden.values)
        data = _management(server)
        response = self.client.post(path, {**hidden.values, **data, 'rack_policy': LOCAL if local else ''})
        self.assertEqual(response.status_code, 302)
        saved = server.connections.get(connection_id='management')
        self.assertEqual((saved.nic_id, saved.port_index, saved.target_zone_id), (data['nic'], 0, data['target_zone']))
        if not local:
            self.assertEqual(getattr(saved, 'rack_policy', ''), '')
        if local:
            self.assertEqual(getattr(saved, 'rack_policy', None), LOCAL,
                             f'BLOCKED {case} lifecycle requires persisted opt-in')
        return plan

    def _calculate(self, plan, count):
        before = {**_inventory(), **_rows(GenerationState, Job)}
        response = self.client.post(_url(plan, 'recalculate'))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, plan.get_absolute_url())
        self.assertEqual(plan.switch_classes.get(switch_class_id='l').calculated_quantity, count)
        self.assertEqual({**_inventory(), **_rows(GenerationState, Job)}, before)

    def _sync(self, plan, expected):
        before = _rows(Job)
        response = self.client.post(_url(plan, 'generate'))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, plan.get_absolute_url())
        self.assertEqual(_rows(Job), before)
        state = GenerationState.objects.get(plan=plan)
        self.assertEqual((state.status, state.device_count, state.cable_count), ('generated', 15, 22))
        self.assertFalse(state.is_dirty())
        self.assertTrue(plan.locality_ranges.exists())
        self.assert_terminations(plan, expected)
        document, csv_edges = _export(plan)
        self.assert_edges(_inventory_edges(document), expected)
        self.assert_edges(csv_edges, expected)
        return state

    def _forced_legacy(self):
        plan = self._plan('R2', local=False)
        self._calculate(plan, 2)
        leaf = plan.switch_classes.get(switch_class_id='l')
        leaf.override_quantity = 3
        leaf.save()
        self._calculate(plan, 2)
        state = self._sync(plan, LEGACY + FRONTEND + MGMT_UPLINKS)
        self.assertNotIn('rack_local_v1', state.snapshot)
        return plan

    def _enqueue(self, plan):
        before = _inventory()
        prior = GenerationState.objects.filter(plan=plan).first()
        previous_jobs = set(Job.objects.values_list('pk', flat=True))
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            response = self.client.post(_url(plan, 'generate_update'))
        self.assertEqual(response.status_code, 302)
        state = GenerationState.objects.get(plan=plan)
        self.assertEqual(state.status, 'queued')
        if prior is not None and 'rack_local_v1' in prior.snapshot:
            self.assertEqual((state.snapshot, state.device_count, state.interface_count, state.cable_count),
                             (prior.snapshot, prior.device_count, prior.interface_count, prior.cable_count),
                             'queueing must preserve the last accepted generation')
        self.assertIsNotNone(state.job_id)
        self.assertEqual(set(Job.objects.values_list('pk', flat=True)) - previous_jobs, {state.job_id})
        self.assertEqual(response.url, state.job.get_absolute_url())
        self.assertEqual(_inventory(), before)
        dispatches = _dispatch(callbacks)
        self.assertEqual(len(dispatches), 1)
        callback = dispatches[0]
        self.assertEqual(callback.func.__name__, 'enqueue')
        self.assertEqual(callback.keywords['job'].pk, state.job_id)
        self.assertEqual(callback.keywords['plan_id'], plan.pk)
        self.assertEqual(callback.keywords['job_id'], str(state.job.job_id))
        self.assertEqual(state.job.user_id, self.user.pk)
        return callback

    def _handle(self, callback):
        # Run the captured application callback, never the outer queue.enqueue.
        handler, = callback.args
        job = callback.keywords['job']
        logger = logging.getLogger('netbox.jobs.DeviceGenerationJob')
        original = list(logger.handlers)
        level = logger.level
        try:
            handler(**callback.keywords)
        finally:
            for added in set(logger.handlers) - set(original):
                logger.removeHandler(added)
            logger.setLevel(level)
        job.refresh_from_db()
        return job

    def test_legacy_sync_and_real_wiring_exports(self):
        plan = self._forced_legacy()
        before = _evidence()
        response = self.client.get(_url(plan, 'export'))
        self.assertEqual((response.status_code, response['Content-Type']), (200, 'application/zip'))
        with ZipFile(BytesIO(response.content)) as zipped, TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch('tempfile.mkstemp', wraps=tempfile.mkstemp) as create:
                _wiring(plan, root / 'w.yaml', split_by_fabric=True)
            self.assertEqual(sum(c.kwargs.get('dir') == str(root) for c in create.call_args_list), 2)
            self.assertCountEqual(zipped.namelist(), ['rack-local-827-frontend.yaml', 'rack-local-827-management.yaml'])
            self.assertCountEqual(_files(root), ['w-frontend.yaml', 'w-management.yaml'])
            # Existing management YAML omits IPMI. The CSV and JSON checks
            # above require all 22 real edges, including those seven links.
            for fabric, expected in [('frontend', FRONTEND), ('management', MGMT_UPLINKS)]:
                self.assert_edges(_yaml_edges(zipped.read(f'rack-local-827-{fabric}.yaml')), expected)
                self.assert_edges(_yaml_edges((root / f'w-{fabric}.yaml').read_text()), expected)
                single = root / 'single.yaml'
                _wiring(plan, single, fabric=fabric)
                self.assert_edges(_yaml_edges(single.read_text()), expected)
        self.assertEqual(_evidence(), before)

    def test_legacy_enqueue_and_captured_job_handler(self):
        plan = self._plan('N2', local=False)
        callback = self._enqueue(plan)
        job = self._handle(callback)
        self.assertEqual(job.status, 'completed', job.error)
        state = GenerationState.objects.get(plan=plan)
        self.assertEqual((state.job_id, state.status, state.device_count, state.cable_count),
                         (job.pk, 'generated', 11, 14))
        self.assert_terminations(plan, [
            ('h-01/mgmt-p0', 'l-01/E1/1'), ('h-02/mgmt-p0', 'l-01/E1/2'),
            ('h-03/mgmt-p0', 'l-02/E1/1'), ('h-04/mgmt-p0', 'l-02/E1/2'),
        ] + FRONTEND[:4] + FRONTEND[-2:] + MGMT_UPLINKS[:4])

    def _rollback(self, plan):
        before = _evidence()
        old_ids = {d['id'] for d in before['Device'] if d['custom_field_data'].get('hedgehog_plan_id') == str(plan.pk)}
        self.assertEqual(len(old_ids), 15)
        observed = []

        class Injected(Exception):
            pass

        def after_new_devices(*args, **kwargs):
            observed.append(set(Device.objects.filter(custom_field_data__hedgehog_plan_id=str(plan.pk))
                                .values_list('pk', flat=True)))
            raise Injected

        with patch.object(DeviceGenerator, '_create_connections', side_effect=after_new_devices):
            with self.assertRaises(Injected):
                DeviceGenerator(plan).generate_all()
        self.assertEqual(len(observed), 1)
        self.assertEqual(len(observed[0]), 15)
        self.assertTrue(old_ids.isdisjoint(observed[0]))
        self.assertEqual(_evidence(), before)

    def test_legacy_captured_handler_reports_real_generation_failure(self):
        plan = self._plan('N2', local=False)
        dispatch = self._enqueue(plan)
        # Replace only the fault site. Exercise the actual job runner's
        # exception boundary without teaching the helper to swallow errors.
        with patch.object(DeviceGenerator, '_create_connections', side_effect=RuntimeError('injected-827')):
            job = self._handle(dispatch)
        self.assertEqual(job.status, 'errored')
        self.assertIn('injected-827', job.error)
        self.assertEqual(GenerationState.objects.get(plan=plan).status, 'failed')
        self.assertFalse(Device.objects.filter(custom_field_data__hedgehog_plan_id=str(plan.pk)).exists())

    def test_legacy_rollback_after_observed_replacement(self):
        self._rollback(self._forced_legacy())

    def test_n1_diagnostics_never_save_partial_counts(self):
        plan = self._plan('N1', local=True)
        before = _evidence()
        result = update_plan_calculations(plan)
        self.assertEqual(result['summary'], {})
        self.assertEqual(len(result['errors']), 2)
        for error in result['errors']:
            self.assertIs(type(error['required']), int)
            self.assertIs(type(error['available']), int)
            self.assertIn(error['rack'], error['error'])
        self.assertEqual([(e['code'], e['switch_class'], e['fabric'], e['zone'], e['rack'],
                           e['required'], e['available']) for e in result['errors']], [
            ('rack_local_capacity', 'l', 'management', 'oob', 'rack-00', 3, 2),
            ('rack_local_capacity', 'l', 'management', 'oob', 'rack-01', 3, 2),
        ])
        self.assertEqual(_evidence(), before)

    def _reject_n2(self, action):
        # Start at the admitted four-port relieved input, then narrow only
        # the eligible zone to the two ports of N2, retaining the last result.
        plan = self._plan('relieved', local=True)
        self._calculate(plan, 2)
        response = self.client.post(_url(plan, 'generate'))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, plan.get_absolute_url())
        state = GenerationState.objects.get(plan=plan)
        self.assertEqual((state.status, state.device_count, state.cable_count), ('generated', 11, 14))
        self.assert_terminations(plan, LOCAL_EDGES[:4] + FRONTEND[:4] + FRONTEND[-2:] + MGMT_UPLINKS[:4])
        zone = plan.switch_classes.get(switch_class_id='l').port_zones.get(zone_type='oob')
        zone.port_spec = '1,2'
        zone.full_clean()
        zone.save()
        before = _evidence()
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            response = self.client.post(_url(plan, action))
        self.assertEqual(_dispatch(callbacks), [])
        self.assertEqual(_evidence(), before)
        self.assertEqual(response.status_code, 302)
        rendered = self.client.get(response.url)
        errors = [str(m) for m in get_messages(rendered.wsgi_request) if m.level == ERROR]
        self.assertEqual(len(errors), 1, errors)
        message, = errors
        for detail in ('rack-00', 'management', 'l/oob'):
            self.assertIn(detail, message)
        self.assertRegex(message, r'(?i)(?:needs?|requires?|required)\D*\b3\b')
        self.assertRegex(message, r'(?i)(?:\b2\b[^.]*available|available\D*\b2\b)')
        self.assertNotIn('rack-01', message)
        self.assertContains(rendered, escape(message))

    def test_n2_recalculate_preserves_last_good_inventory(self):
        self._reject_n2('recalculate')

    def test_n2_generate_preserves_last_good_inventory(self):
        self._reject_n2('generate')

    def test_n2_generate_update_preserves_last_good_inventory(self):
        self._reject_n2('generate_update')

    def test_r2_snapshot_rollback_and_incomplete_evidence(self):
        plan = self._plan('R2', local=True)
        self._calculate(plan, 3)
        state = self._sync(plan, LOCAL_EDGES + FRONTEND + MGMT_UPLINKS)
        self.assertIsInstance(state.snapshot.get('rack_local_v1'), dict)
        self.assertTrue(state.snapshot['rack_local_v1'])
        self.assertEqual(state.sync_display_state(), 'in_sync')
        self._rollback(plan)
        del state.snapshot['rack_local_v1']
        state.save(update_fields=['snapshot'])
        state.refresh_from_db()
        self.assertNotEqual(state.sync_display_state(), 'in_sync')
        self.assertTrue(state.is_dirty())
        for malformed in ({}, {'version': 'future'}, 'unreadable'):
            with self.subTest(malformed=malformed):
                state.snapshot['rack_local_v1'] = malformed
                state.save(update_fields=['snapshot'])
                state.refresh_from_db()
                self.assertNotEqual(state.sync_display_state(), 'in_sync')
                self.assertTrue(state.is_dirty())

    def test_r2_wiring_refuses_incomplete_output_before_writing(self):
        plan = self._plan('R2', local=True)
        self._calculate(plan, 3)
        self._sync(plan, LOCAL_EDGES + FRONTEND + MGMT_UPLINKS)
        before = _evidence()
        required = (
            'rack_local_wiring_unsupported',
            'Management wiring cannot include all rack-local IPMI links.',
            'Use inventory JSON and interface connections CSV.',
            'export_plan_inventory_json', 'export_interface_connections_csv',
        )
        response = self.client.get(_url(plan, 'export'))
        self.assertEqual(response.status_code, 400)
        self.assertNotIn('Content-Disposition', response)
        for text in required:
            self.assertContains(response, text, status_code=400)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            _wiring(plan, root / 'good.yaml', fabric='frontend')
            self.assert_edges(_yaml_edges((root / 'good.yaml').read_text()), FRONTEND)
            for mode in ({}, {'fabric': 'management'}, {'split_by_fabric': True}):
                for existing in (False, True):
                    with self.subTest(mode=mode, existing=existing), TemporaryDirectory() as path:
                        directory = Path(path)
                        if existing:
                            for name in ('w.yaml', 'w-frontend.yaml', 'w-management.yaml'):
                                (directory / name).write_bytes(b'previous-' + name.encode())
                        files = _files(directory)
                        with patch('tempfile.mkstemp', wraps=tempfile.mkstemp) as create:
                            with self.assertRaises(CommandError) as failure:
                                _wiring(plan, directory / 'w.yaml', **mode)
                        self.assertFalse(any(c.kwargs.get('dir') == str(directory) for c in create.call_args_list))
                        self.assertEqual(_files(directory), files)
                        for text in required:
                            self.assertIn(text, str(failure.exception))
        self.assertEqual(_evidence(), before)

    def test_stale_job_cannot_replace_accepted_inventory(self):
        plan = self._plan('R2', local=True)
        self._calculate(plan, 3)
        prior = self._sync(plan, LOCAL_EDGES + FRONTEND + MGMT_UPLINKS)
        before = _inventory()
        dispatch = self._enqueue(plan)
        zone = plan.switch_classes.get(switch_class_id='l').port_zones.get(zone_type='oob')
        zone.port_spec = '1,2,3'
        zone.full_clean()
        zone.save()
        job = self._handle(dispatch)
        self.assertIn(job.status, ('failed', 'errored'))
        self.assertIn('rack_local_stale', str(job.error) + str(job.log_entries))
        state = GenerationState.objects.get(plan=plan)
        self.assertEqual(state.job_id, job.pk)
        self.assertNotIn(state.status, ('generated', 'queued', 'in_progress'))
        self.assertEqual((state.snapshot, state.device_count, state.interface_count, state.cable_count),
                         (prior.snapshot, prior.device_count, prior.interface_count, prior.cable_count))
        self.assertEqual(_inventory(), before)

    def test_current_job_can_generate_local_inventory(self):
        plan = self._plan('R2', local=True)
        self._calculate(plan, 3)
        dispatch = self._enqueue(plan)
        job = self._handle(dispatch)
        self.assertEqual(job.status, 'completed', job.error)
        state = GenerationState.objects.get(plan=plan)
        self.assertEqual((state.status, state.job_id, state.device_count, state.cable_count),
                         ('generated', job.pk, 15, 22))
        self.assertTrue(state.snapshot.get('rack_local_v1'))
        self.assert_terminations(plan, LOCAL_EDGES + FRONTEND + MGMT_UPLINKS)
        self.assertCountEqual(
            Device.objects.filter(custom_field_data__hedgehog_plan_id=str(plan.pk), name__startswith='l-')
            .values_list('name', 'rack__name', 'position', 'face'),
            [('l-01', 'rack-00', 1, 'front'), ('l-02', 'rack-01', 1, 'front'),
             ('l-03', 'rack-02', 1, 'front')],
        )

    def test_superseded_job_cannot_take_ownership_from_newer_attempt(self):
        # Simulate an ownership change. Concurrent requests need separate coverage.
        plan = self._plan('R2', local=True)
        self._calculate(plan, 3)
        dispatch = self._enqueue(plan)
        state = GenerationState.objects.get(plan=plan)
        newer = DeviceGenerationJob.enqueue(name='newer attempt', user=self.user, plan_id=plan.pk)
        self.assertNotEqual(state.job_id, newer.pk)
        state.job = newer
        state.save(update_fields=['job'])
        before = _inventory(), _rows(GenerationState, PlanSwitchClass), Job.objects.filter(pk=newer.pk).values().get()
        old = self._handle(dispatch)
        self.assertIn(old.status, ('failed', 'errored'))
        self.assertIn('rack_local_stale', str(old.error) + str(old.log_entries))
        self.assertEqual((_inventory(), _rows(GenerationState, PlanSwitchClass),
                          Job.objects.filter(pk=newer.pk).values().get()), before)
