"""#827 · direct Generate after leaving rack-local placement (decision 8178257552)."""
from collections import defaultdict
from unittest.mock import patch

from django.contrib.messages import ERROR, SUCCESS, get_messages
from django.db import connections
from django.test import TestCase

from core.models import Job
from dcim.models import Cable, CableTermination, Device, Interface

from netbox_hedgehog.models.topology_planning import (
    GenerationState, RackAcceptance, RackAttempt, RackOptOut,
)

from . import test_rack_local_boundaries as boundary
from . import test_rack_local_calculation as calculation
from . import test_rack_local_drafts as drafts
from . import test_rack_local_lifecycle as lifecycle
from .test_rack_local_authoring import LOCAL
from .test_rack_local_contract import (
    FRONTEND, LEGACY, MGMT_UPLINKS, PhysicalChecks, _export, _inventory_edges, _pair_delta, _pairs,
)
from .test_rack_local_lifecycle import _dispatch, _rows, _url
from .test_rack_local_physical import POOLED_SEVEN, _ports, _switch
from .test_rack_local_recovery import _stored
from .test_rack_local_storage import _decision
from .test_rack_local_transaction_inventory import assert_physical, assert_test_target, inventory_ids


def _snapshot():
    return {**_stored(), **_rows(RackAcceptance, RackAttempt, RackOptOut)}


def _installed_pairs(cables):
    """Read both termination rows even when generation reports the wrong totals."""
    sides = defaultdict(dict)
    for end in CableTermination.objects.filter(cable__in=cables):
        port = end.termination
        if not isinstance(port, Interface) or end.cable_end in sides[end.cable_id]:
            raise AssertionError(f'Invalid termination on cable {end.cable_id}')
        sides[end.cable_id][end.cable_end] = f'{port.device.name}/{port.name}'
    return [(sides[pk]['A'], sides[pk]['B']) for pk in cables.values_list('pk', flat=True)]


class DirectGenerateOptOutTests(PhysicalChecks, TestCase):
    _plan = lifecycle.RackLocalLifecycleTests._plan
    _calculate = lifecycle.RackLocalLifecycleTests._calculate
    _choose = drafts.RackDraftTests._choose
    _read = boundary.RackPresentationTests._read
    _preview = boundary.RackPresentationTests._preview
    _detail = calculation.RackOperatorDisplayTests._detail
    _switches = calculation.RackOperatorDisplayTests._switches
    _check_saved = calculation.RackOperatorDisplayTests._check_saved

    def setUp(self):
        assert_test_target(self)
        lifecycle.RackLocalLifecycleTests.setUp(self)
        self.plan = self._plan('R2', local=False)
        self.outside = inventory_ids()
        self._calculate(self.plan, 2)
        self.url = _url(self.plan, 'generate')
        # Keep this ordinary confirmation open while another tab changes policy.
        page = self._preview(self.plan)
        self.assertIn(('Devices', '14'), boundary._cells(page))
        form, = [f for f in boundary._nodes(page, 'form')
                 if 'Generate Devices' in boundary._generate_buttons(f, self.url)]
        self.data = {attrs['name']: attrs['value'] for node in boundary._nodes(form, 'input')
                     if (attrs := dict(node.attributes)).get('type') == 'hidden' and 'disabled' not in attrs}
        self.assertIn('csrfmiddlewaretoken', self.data)

    def _round_trip(self, *, fail_calculation=False):
        self._choose(self.plan, LOCAL)
        self._calculate(self.plan, 3)
        self._check_saved(self._detail(self.plan), '3', '2')
        self.assertIsNone(_switch(self.plan, 'l').override_quantity)
        if fail_calculation:
            _ports(self.plan, 'l', 'oob', [1, 2])
            before = _snapshot()
            page = self.client.post(_url(self.plan, 'recalculate'), follow=True)
            self.assertContains(page, 'rack-00 needs 3 management ports')
            self.assertEqual(_snapshot(), before)
            _ports(self.plan, 'l', 'oob', [1, 2, 3, 4])
        self._choose(self.plan, '')
        leaf = _switch(self.plan, 'l')
        self.assertIsNone(leaf.override_quantity)
        table = self._switches(self._detail(self.plan))
        row, = [r for r in boundary._cells(table) if r[0] == 'l']
        self.assertEqual(row[-1], str(leaf.effective_quantity))
        if leaf.calculated_quantity is not None:
            self.assertEqual(row[-3], str(leaf.calculated_quantity))
        self.before_post = (leaf.calculated_quantity, leaf.effective_quantity, boundary._cells(table)[0][-3:])

    def _submit(self, *, allow_refusal=False, held=False, override=False):
        before = _snapshot()
        db = connections['default']
        with self.captureOnCommitCallbacks(execute=False) as callbacks, \
                patch.object(db, 'on_commit', wraps=db.on_commit) as registered, \
                boundary._observe_writes() as writes:
            response = self.client.post(self.url, self.data)
        messages = list(get_messages(response.wsgi_request))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(_dispatch(callbacks), [])
        self.assertEqual(_rows(Job)['Job'], before['Job'])
        errors = [str(m) for m in messages if m.level >= ERROR]
        successes = [str(m) for m in messages if m.level == SUCCESS]
        if held or (allow_refusal and errors):
            self.assertIn(response.url, (self.plan.get_absolute_url(), self.url))
            self.assertEqual(successes, [])
            self.assertEqual(len(errors), 1)
            if held:
                self.assertIn('Stored rack-local evidence cannot be verified', errors[0])
            else:
                # A generic calculation error or an unrelated preflight failure
                # cannot stand in for refusing stale saved quantities.
                self.assertIn('Saved switch quantities do not match the current design.', errors[0])
                self.assertIn('Run Calculate design before generating devices.', errors[0])
            self.assertEqual(writes, [])
            registered.assert_not_called()
            self.assertEqual(callbacks, [])
            self.assertEqual(_snapshot(), before)
            return

        self.assertEqual(errors, [])
        self.assertEqual(response.url, self.plan.get_absolute_url())
        self.assertTrue(any('Generation complete' in m for m in successes), successes)
        state = GenerationState.objects.get(plan=self.plan)
        scope = {'custom_field_data__hedgehog_plan_id': str(self.plan.pk)}
        cables = Cable.objects.filter(**scope)
        observed = (state.status, state.device_count, state.cable_count,
                    Device.objects.filter(**scope).count(), cables.count())
        expected = LEGACY + FRONTEND + MGMT_UPLINKS if override else POOLED_SEVEN + FRONTEND + MGMT_UPLINKS[:4]
        installed = _installed_pairs(cables)
        document, csv = _export(self.plan)
        self.assert_edges(_inventory_edges(document), installed)
        self.assert_edges(csv, installed)
        self.assert_terminations(self.plan, installed)
        delta = _pair_delta(installed, expected)
        self.assertEqual(observed, ('generated', 15, 22, 15, 22) if override else ('generated', 14, 20, 14, 20),
                         (getattr(self, 'before_post', None), successes, state.sync_display_state(), delta))
        self.assertEqual(state.sync_display_state(), 'in_sync')
        self.assertEqual(_pairs(installed), _pairs(expected))
        leaf = _switch(self.plan, 'l')
        self.assertEqual((leaf.calculated_quantity, leaf.override_quantity, leaf.effective_quantity),
                         (2, 3, 3) if override else (2, None, 2))
        if not override:
            assert_physical(self, self.plan, local=False, outside=self.outside)

    def test_ordinary_confirmation(self):
        self._submit()

    def test_explicit_override_remains_authoritative(self):
        leaf = _switch(self.plan, 'l')
        leaf.override_quantity = 3
        leaf.save()
        self._calculate(self.plan, 2)
        self._submit(override=True)

    def test_direct_after_opt_out(self):
        self._round_trip()
        self._submit(allow_refusal=True)

    def test_recalculate_after_opt_out(self):
        self._round_trip()
        self._calculate(self.plan, 2)
        self._submit()

    def test_direct_after_failed_local_calculation_and_opt_out(self):
        self._round_trip(fail_calculation=True)
        self._submit(allow_refusal=True)

    def test_prior_ordinary_result_after_opt_out(self):
        self._submit()
        self._round_trip()
        assert_physical(self, self.plan, local=False, outside=self.outside)
        self._submit(allow_refusal=True)

    def test_protected_history_still_refuses_after_opt_out(self):
        self._round_trip()
        row = self.plan.server_classes.get().connections.get(connection_id='management')
        _decision(self.plan, connection_id=row.pk)
        self._submit(held=True)


class SavedQuantityAdmissionTests(TestCase):
    """Exercise the shared writer and job independently of the HTTP refusal."""

    _enqueue = lifecycle.RackLocalLifecycleTests._enqueue
    _handle = lifecycle.RackLocalLifecycleTests._handle
    _calculate = lifecycle.RackLocalLifecycleTests._calculate
    _choose = drafts.RackDraftTests._choose

    @classmethod
    def setUpTestData(cls):
        from .rack_local_fixture import build_legacy_plan

        assert_test_target(cls())
        cls.plan = build_legacy_plan('R2')

    def setUp(self):
        lifecycle.RackLocalLifecycleTests.setUp(self)
        self._calculate(self.plan, 2)

    def _stale(self):
        self._choose(self.plan, LOCAL)
        self._calculate(self.plan, 3)
        self._choose(self.plan, '')
        self.assertEqual(_switch(self.plan, 'l').effective_quantity, 3)

    def _refused(self, operation):
        from django.core.exceptions import ValidationError
        from .test_rack_local_safety import _observe

        before = _snapshot()
        with boundary._observe_writes() as writes, _observe('_cleanup_generated_objects') as cleanup:
            with self.assertRaisesMessage(ValidationError, 'Saved switch quantities do not match') as caught:
                operation()
        self.assertEqual(caught.exception.code, 'stale_switch_quantities')
        cleanup.assert_not_called()
        self.assertEqual(writes, [])
        self.assertEqual(_snapshot(), before)

    def test_new_generator_refuses_before_defaults(self):
        from netbox_hedgehog.services.device_generator import DeviceGenerator

        self._stale()
        self._refused(lambda: DeviceGenerator(self.plan))

    def test_retained_generator_rechecks_after_opt_out(self):
        from netbox_hedgehog.services.device_generator import DeviceGenerator

        writer = DeviceGenerator(self.plan)
        self._stale()
        self._refused(writer.generate_all)

    def test_no_defaults_for_missing_management_counts(self):
        from netbox_hedgehog.services.device_generator import DeviceGenerator

        self.plan.switch_classes.update(calculated_quantity=None)
        with boundary._observe_writes() as writes:
            writer = DeviceGenerator(self.plan)
        self.assertEqual(writes, [])
        self._refused(writer.generate_all)
        self._calculate(self.plan, 2)
        outside = inventory_ids()
        writer.generate_all()
        assert_physical(self, self.plan, local=False, outside=outside)

    def test_prefetched_local_counts_do_not_survive_recalculation(self):
        from netbox_hedgehog.services.device_generator import DeviceGenerator

        self._stale()
        saved = type(self.plan).objects.prefetch_related('switch_classes').get(pk=self.plan.pk)
        self._calculate(self.plan, 2)
        cached = {row.switch_class_id: row.effective_quantity for row in saved.switch_classes.all()}
        self.assertEqual(cached['l'], 3)
        outside = inventory_ids()
        DeviceGenerator(saved).generate_all()
        assert_physical(self, self.plan, local=False, outside=outside)

    def test_management_spine_alone_is_stale(self):
        from netbox_hedgehog.services.device_generator import DeviceGenerator

        # With two leaves the ordinary minimum is one spine. Drop the
        # explicit two-spine override and retain the previous minimum of two.
        spine = _switch(self.plan, 'm')
        self.assertEqual((spine.calculated_quantity, spine.override_quantity), (1, 2))
        spine.override_quantity = None
        spine.calculated_quantity = 2
        spine.save()
        self._refused(lambda: DeviceGenerator(self.plan))

    def test_ordinary_management_edit_also_requires_fresh_quantities(self):
        from netbox_hedgehog.services.device_generator import DeviceGenerator

        # No policy change. Seven servers on three ports per leaf need three.
        self.assertFalse(self.plan.server_classes.get().connections.exclude(rack_policy='').exists())
        _ports(self.plan, 'l', 'oob', [1, 2, 3])
        self._refused(lambda: DeviceGenerator(self.plan))
        self._calculate(self.plan, 3)
        DeviceGenerator(self.plan)

    def test_old_handler_cannot_claim_replacement_on_stale_counts(self):
        from netbox_hedgehog.jobs.device_generation import DeviceGenerationJob
        from .test_rack_local_lifecycle import _inventory
        from .test_rack_local_safety import _observe

        dispatch = self._enqueue(self.plan)
        replacement = DeviceGenerationJob.enqueue(name='replacement', user=self.user, plan_id=self.plan.pk)
        self.assertEqual(GenerationState.objects.filter(plan=self.plan, status='queued').update(job=replacement), 1)
        # Simulate a saved quantity changing while the web editor is locked.
        self.assertEqual(self.plan.switch_classes.filter(switch_class_id='l', calculated_quantity=2)
                         .update(calculated_quantity=3), 1)
        before = _inventory(), _rows(GenerationState)
        with _observe('__init__') as writer:
            job = self._handle(dispatch)
        self.assertIn(job.status, ('errored', 'failed'))
        self.assertIn('stale_switch_quantities: Saved switch quantities do not match',
                      str(job.error) + str(job.log_entries))
        writer.assert_not_called()
        self.assertEqual((_inventory(), _rows(GenerationState)), before)
