"""#827 recovery RED, decisions 8126620773 and 8126649807.

Both inventories are genuinely pooled. Only the saved evidence is corrupted
in these TestCase copies. Nothing here certifies a committed local result.
"""
import json
import tempfile
from contextlib import contextmanager
from dataclasses import asdict
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import TestCase
from django.test.html import parse_html
from django.urls import reverse

from dcim.models import CablePath, InterfaceTemplate

from netbox_hedgehog.models.topology_planning import GenerationState
from netbox_hedgehog.services.rack_calculation import resolve_rack_plan
from netbox_hedgehog.utils.snapshot_builder import build_plan_snapshot

from . import test_rack_local_drafts as drafts
from . import test_rack_local_lifecycle as lifecycle
from .rack_local_fixture import build_legacy_plan
from .test_rack_local_authoring import LOCAL, PREFIX, _copy_to, _second_draft
from .test_rack_local_boundaries import _cells, _nodes, _observe_writes
from .test_rack_local_contract import FRONTEND, MGMT_UPLINKS, _export, _inventory_edges, _pairs
from .test_rack_local_lifecycle import _files, _rows, _url
from .test_rack_local_physical import POOLED_SEVEN
from .test_rack_local_red import _Select
from .test_rack_local_transaction import _snapshot
from .test_rack_local_transaction_inventory import assert_physical, assert_test_target, ordinary


HTTP = ('export', 'bom_csv', 'bom_per_device_csv', 'bom_comparison_csv')
CLI = (
    ('export_plan_inventory_json', {}),
    ('export_interface_connections_csv', {}),
    ('export_plan_bom', {}),
    ('export_wiring_yaml', {'split_by_fabric': True}),
)
DRAFT = 'rack_policy_drafts'
RESULT = 'rack_local_v1'
REFUSAL = r'(?i)\brack-local (?:generation and exports are unavailable|evidence|snapshot|inventory)\b'


def _stored():
    # All plans, including their untagged children, through rows and jobs.
    return {**_snapshot(), **_rows(CablePath, InterfaceTemplate)}


class RackRecoveryTests(TestCase):
    setUp = lifecycle.RackLocalLifecycleTests.setUp
    _choose = drafts.RackDraftTests._choose

    @classmethod
    def setUpTestData(cls):
        check = cls()
        assert_test_target(check)
        cls.plan = build_legacy_plan('R2')
        other = _second_draft(cls.plan)
        _copy_to(cls.plan.server_classes.get().connections.get(connection_id='management'),
                 server_class=other, nic=other.nics.get(nic_id='mgmt'),
                 target_zone=other.plan.switch_classes.get(switch_class_id='l').port_zones.get(zone_type='oob'))
        cls.other = other.plan
        call_command('generate_devices', cls.other.pk, site='other-827', stdout=StringIO())
        ordinary(check, cls.plan)
        for plan in (cls.plan, cls.other):
            state = GenerationState.objects.get(plan=plan)
            check.assertEqual((state.status, state.device_count, state.cable_count), ('generated', 14, 20))
            check.assertNotIn(DRAFT, state.snapshot)
            check.assertNotIn(RESULT, state.snapshot)
            check.assertEqual(state.sync_display_state(), 'in_sync')
        cls.original = GenerationState.objects.get(plan=cls.plan).snapshot
        assert_physical(check, cls.plan, local=False)

    def _edit(self, value):
        self._choose(self.plan, value)
        row = self.plan.server_classes.get().connections.get(connection_id='management')
        page = self.client.get(reverse(PREFIX + 'edit', args=[row.pk]))
        self.assertEqual(page.status_code, 200)
        control = _Select(page, 'rack_policy')
        self.assertEqual(control.control_count, 1)
        selected = [v for v, marked, _ in control.options if marked]
        self.assertEqual(selected or [control.options[0][0]], [value])
        return row

    def _save_copy(self, snapshot):
        states = GenerationState.objects.filter(plan=self.plan)
        self.assertEqual(states.update(snapshot=snapshot), 1)
        # JSON type matters, including false versus integer zero.
        self.assertEqual(json.dumps(states.get().snapshot, sort_keys=True), json.dumps(snapshot, sort_keys=True))

    def _history(self, stage):
        self._edit(LOCAL)
        self.assertEqual(GenerationState.objects.get(plan=self.plan).snapshot, self.original)
        draft = build_plan_snapshot(self.plan)
        self.assertTrue(draft[DRAFT])
        self.assertNotIn(RESULT, draft)
        self._save_copy(draft)
        if stage != 'active':
            row = self._edit('')
            if stage == 'removed':
                row.delete()
                remaining = self.plan.server_classes.get().connections.filter(connection_id='management')
                self.assertFalse(remaining.exists())
        self.assertEqual(GenerationState.objects.get(plan=self.plan).snapshot, draft)

    @contextmanager
    def _read_only(self):
        before = _stored()
        assert_physical(self, self.plan, local=False)
        with patch.object(connection, 'on_commit', wraps=connection.on_commit) as registered, \
                self.captureOnCommitCallbacks(execute=False) as callbacks, _observe_writes() as writes:
            yield
        after = _stored()
        self.assertEqual([model for model in before if before[model] != after[model]], [])
        self.assertEqual(writes, [])
        registered.assert_not_called()
        self.assertEqual(callbacks, [])
        assert_physical(self, self.plan, local=False)

    def _status(self, plan):
        page = self.client.get(plan.get_absolute_url())
        self.assertEqual(page.status_code, 200)
        self.assertTemplateUsed(page, 'netbox_hedgehog/topologyplan.html')
        root = parse_html(page.content.decode())
        status, = [row[1] for row in _cells(root) if len(row) == 2 and row[0] == 'Device Generation']
        links = {dict(link.attributes).get('href') for link in _nodes(root, 'a')}
        return status, links.intersection(_url(plan, action) for action in HTTP)

    def _unknown(self):
        # A marker can also cause ordinary drift. Only unknown distinguishes that case.
        with self._read_only():
            state = GenerationState.objects.get(plan=self.plan)
            observed = state.is_dirty(), state.sync_display_state(), state.plan.needs_regeneration
        self.assertEqual(observed, (True, 'snapshot_incomplete', True))

    def _warning(self):
        with self._read_only():
            status, downloads = self._status(self.plan)
        with self.subTest(check='sync'):
            self.assertRegex(status, r'(?i)^sync unknown\b')
            self.assertNotRegex(status, r'(?i)\bin sync\b|plan has changed')
        with self.subTest(check='reason'):
            self.assertRegex(status, r'(?i)incomplete|cannot (?:be )?(?:confirm|verif)|unverified')
        with self.subTest(check='downloads'):
            self.assertFalse(downloads)

    def test_equal_saved_draft_is_dirty(self):
        self._history('active')
        self.assertEqual(GenerationState.objects.get(plan=self.plan).snapshot, build_plan_snapshot(self.plan))
        self._unknown()

    def test_equal_saved_draft_displays_unknown(self):
        self._history('active')
        self._warning()

    def test_opt_out_does_not_repair_evidence(self):
        self._history('blank')
        self._unknown()

    def test_opt_out_displays_unknown(self):
        self._history('blank')
        self._warning()

    def test_connection_removal_does_not_repair_evidence(self):
        self._history('removed')
        self._unknown()

    def test_connection_removal_displays_unknown(self):
        self._history('removed')
        self._warning()

    def test_untrustworthy_marker_values_after_opt_out(self):
        self._history('blank')
        for key in (DRAFT, RESULT):
            for payload in (None, False, [], {}, 'broken', {'version': 'future'}):
                with self.subTest(key=key, payload=payload):
                    self._save_copy({**self.original, key: payload})
                    self._unknown()

    def test_false_markers_with_active_intent(self):
        self._edit(LOCAL)
        current = build_plan_snapshot(self.plan)
        self.assertTrue(current[DRAFT])
        for key in (DRAFT, RESULT):
            with self.subTest(key=key):
                self._save_copy({**current, key: False})
                self._unknown()

    def test_marker_remains_unknown_even_with_no_other_difference_after_removal(self):
        self._history('removed')
        current = build_plan_snapshot(self.plan)
        self.assertNotIn(DRAFT, current)
        self.assertNotIn(RESULT, current)
        for key in (DRAFT, RESULT):
            with self.subTest(key=key):
                self._save_copy({**current, key: None})
                self._unknown()

    def test_valid_design_projection_cannot_certify_pooled_rows(self):
        # Deliberately plausible, not a claim about a future on-disk schema.
        self._edit(LOCAL)
        layout = resolve_rack_plan(self.plan, save=False)
        self.assertEqual(layout.errors, [])
        self.assertEqual((len(layout.placements), len(layout.links)), (15, 22))
        projection = json.loads(json.dumps({'version': 1, 'plan': self.plan.pk, **asdict(layout)}))
        for case, base, marker in (
            ('unwitnessed', self.original, projection),
            ('mixed', build_plan_snapshot(self.plan), projection),
            ('wrong plan', self.original, {**projection, 'plan': self.other.pk}),
            ('reordered', self.original, {**projection, 'links': projection['links'][::-1]}),
            ('future', self.original, {**projection, 'version': 2}),
            ('wrong type', self.original, {**projection, 'version': True}),
        ):
            with self.subTest(case=case):
                self._save_copy({**base, RESULT: marker})
                self._unknown()

    def _refusal(self, message):
        self.assertRegex(message, REFUSAL)
        self.assertNotIn(self.other.name, message)

    def _http(self, plan, *, allowed):
        for action in HTTP:
            with self.subTest(action=action):
                response = self.client.get(_url(plan, action))
                observed = (response.status_code, 'Content-Disposition' in response)
                self.assertEqual(observed, (200, True) if allowed else (400, False))
                if allowed:
                    self.assertIn('attachment', response['Content-Disposition'])
                    self.assertTrue(response.content)
                else:
                    self._refusal(response.content.decode())

    def _cli(self, plan, *, allowed):
        for name, flags in CLI:
            for existing in (False, True):
                with self.subTest(command=name, existing=existing), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    names = ['out-frontend.yaml', 'out-management.yaml'] if flags else ['out.yaml']
                    if existing:
                        for filename in names:
                            (root / filename).write_bytes(b'previous')
                    before = _files(root)
                    refusal = None
                    with patch('tempfile.mkstemp', wraps=tempfile.mkstemp) as create:
                        try:
                            call_command(name, plan.pk, output=str(root / 'out.yaml'), stdout=StringIO(), **flags)
                        except CommandError as exc:
                            refusal = exc
                    attempts = sum(Path(c.kwargs['dir']) == root for c in create.call_args_list
                                   if c.kwargs.get('dir') is not None)
                    after = _files(root)
                    if allowed:
                        self.assertIsNone(refusal)
                        self.assertCountEqual(after, names)
                        # Positive witness for the same directory observer used on refusal.
                        self.assertGreater(attempts, 0)
                        self.assertTrue(all(data and data != b'previous' for data in after.values()))
                    else:
                        self.assertEqual((refusal is not None, attempts, before == after), (True, 0, True))
                        self.assertNotEqual(refusal.returncode, 0)
                        self._refusal(str(refusal))

    def test_active_draft_blocks_http(self):
        self._history('active')
        with self._read_only():
            self._http(self.plan, allowed=False)

    def test_active_draft_blocks_cli(self):
        self._history('active')
        with self._read_only():
            self._cli(self.plan, allowed=False)

    def test_opt_out_blocks_http(self):
        self._history('blank')
        with self._read_only():
            self._http(self.plan, allowed=False)

    def test_opt_out_blocks_cli(self):
        self._history('blank')
        with self._read_only():
            self._cli(self.plan, allowed=False)

    def test_connection_removal_blocks_http(self):
        self._history('removed')
        with self._read_only():
            self._http(self.plan, allowed=False)

    def test_connection_removal_blocks_cli(self):
        self._history('removed')
        with self._read_only():
            self._cli(self.plan, allowed=False)

    def _empty_result(self):
        self._history('blank')
        self._save_copy({**self.original, RESULT: {}})

    def test_empty_result_displays_unknown(self):
        self._empty_result()
        self._warning()

    def test_empty_result_blocks_http(self):
        self._empty_result()
        with self._read_only():
            self._http(self.plan, allowed=False)

    def test_empty_result_blocks_cli(self):
        self._empty_result()
        with self._read_only():
            self._cli(self.plan, allowed=False)

    def test_saved_draft_blocks_rebuild_after_removal(self):
        self._history('removed')
        with self._read_only(), self.assertRaisesRegex(CommandError, r'(?i)rack-local snapshot'):
            call_command('rebuild_generation_snapshot', '--plan', str(self.plan.pk), stdout=StringIO())

    def test_marker_free_reversal_restores_ordinary_result(self):
        self._edit(LOCAL)
        self.assertTrue(GenerationState.objects.get(plan=self.plan).is_dirty())
        self._edit('')
        with self._read_only():
            self.assertEqual(GenerationState.objects.get(plan=self.plan).snapshot, self.original)
            status, links = self._status(self.plan)
            self.assertRegex(status, r'^In Sync\b')
            self.assertIn(_url(self.plan, 'export'), links)
            self._http(self.plan, allowed=True)
            self._cli(self.plan, allowed=True)

    def test_neighbor_still_recovers_and_exports(self):
        self._history('blank')
        other = GenerationState.objects.get(plan=self.other)
        before = _stored()
        self.assertEqual(GenerationState.objects.filter(pk=other.pk).update(snapshot={}), 1)
        self.assertTrue(GenerationState.objects.get(pk=other.pk).is_dirty())
        call_command('rebuild_generation_snapshot', '--plan', str(self.other.pk), '--only-empty', stdout=StringIO())
        self.assertEqual(_stored(), before)
        with self._read_only():
            self.assertEqual(GenerationState.objects.get(pk=other.pk).sync_display_state(), 'in_sync')
            self._http(self.other, allowed=True)
            self._cli(self.other, allowed=True)
            inventory, csv = _export(self.other)
            self.assertEqual(inventory['metadata']['plan_id'], self.other.pk)
            expected = _pairs(POOLED_SEVEN + FRONTEND + MGMT_UPLINKS[:4])
            self.assertEqual(_pairs(_inventory_edges(inventory)), expected)
            self.assertEqual(_pairs(csv), expected)
