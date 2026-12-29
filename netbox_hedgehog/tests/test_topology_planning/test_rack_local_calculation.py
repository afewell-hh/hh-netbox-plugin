"""Calculation-only checks. No generation prerequisite and no inference from saved totals."""
from dcim.models import InterfaceTemplate
from django.db import transaction
from django.test import TestCase

from netbox_hedgehog.models.topology_planning import GenerationState
from netbox_hedgehog.services.rack_calculation import resolve_rack_plan
from netbox_hedgehog.utils.topology_calculations import update_plan_calculations

from . import test_rack_local_boundaries as boundary
from . import test_rack_local_drafts as drafts
from . import test_rack_local_lifecycle as lifecycle
from . import test_rack_local_physical as physical
from .test_rack_local_contract import FRONTEND, HOSTS, LOCAL, MGMT_UPLINKS
from .test_rack_local_lifecycle import _url


class RackResolutionTests(TestCase):
    setUp = physical.RackPhysicalTests.setUp
    _draft = physical.RackPhysicalTests._draft
    _height = physical.RackPhysicalTests._height
    _change = physical.RackPhysicalTests._change
    _refusal = physical.RackPhysicalTests._refusal
    _read = boundary.RackPresentationTests._read
    _preview = boundary.RackPresentationTests._preview

    def _links(self, plan, expected, count):
        with boundary._observe_writes() as writes:
            result = resolve_rack_plan(plan)
        self.assertEqual(writes, [])
        self.assertEqual(result.errors, [])
        self.assertEqual(result.summary, {
            'l': dict(calculated=count, override=None, effective=count),
            'a': dict(calculated=1, override=1, effective=1),
            'm': dict(calculated=2, override=2, effective=2),
            'f': dict(calculated=1, override=2, effective=2),
        })
        actual = [(f'{a.name}/{a.interface}', f'{b.name}/{b.interface}') for a, b in result.links]
        self.assertCountEqual(actual, expected)
        terminals = [end for pair in actual for end in pair]
        self.assertEqual(len(set(terminals)), len(terminals))
        self.assertEqual(result.totals['Cables'], len(expected))
        return result

    def test_plan_before_calculation_and_after_resize(self):
        plan = self._draft(local=True)
        result = self._links(plan, LOCAL + MGMT_UPLINKS + FRONTEND, 3)
        self.assertEqual(result.pooled, 2)
        self.assertEqual([(r.rack, u) for r in result.racks for u in r.host_positions],
                         [pos[:2] for pos in HOSTS.values()])
        self.assertEqual(update_plan_calculations(plan), {'summary': result.summary, 'errors': []})
        for qty, leaves, minimum in [(6, 2, 1), (7, 3, 2)]:
            with self.subTest(qty=qty):
                plan.server_classes.update(quantity=qty)
                saved = update_plan_calculations(plan)
                self.assertEqual(saved['errors'], [])
                self.assertEqual(dict(plan.switch_classes.values_list('switch_class_id', 'calculated_quantity')),
                                 {'l': leaves, 'm': minimum, 'a': 1, 'f': 1})
                self.assertEqual(saved['summary']['m']['effective'], 2)

    def test_numeric_assignments_to_both_spines(self):
        result = self._links(self._draft(local=True, ordering=True), physical._ten_edges(True), 10)
        self.assertEqual([(a.ordinal, b.ordinal) for a, b in result.links if b.class_id == 'm'],
                         [(i, s) for i in range(1, 11) for s in (1, 2)])

    def test_three_thirteen_u_servers_leave_room(self):
        plan = self._draft(local=True)
        self._height(plan, 13)
        result = self._links(plan, LOCAL + MGMT_UPLINKS + FRONTEND, 3)
        self.assertEqual([r.host_positions for r in result.racks], [(30, 17, 4), (30, 17, 4), (30,)])

    def test_catalog_and_identity_drift_preserve_accepted_counts(self):
        plan = self._draft(local=True)
        self.assertEqual(update_plan_calculations(plan)['errors'], [])
        cases = {
            'wrong_access_medium': ('port', 'E1/2', ['rack-00', 'rack-01']),
            'missing_access_template': ('port', 'E1/2', ['rack-00', 'rack-01']),
            'wrong_nic_medium': ('port', 'mgmt.*p0', ['rack-00', 'rack-01', 'rack-02']),
            'short_spine': ('spine', 'management', None),
            'duplicate_rack': ('conflict', 'rack-fixed', None),
            'duplicate_leaf': ('conflict', 'l-fixed', None),
            'equal_override': ('conflict', 'override', None),
            'membership_only': ('unsupported', 'membership|position', None),
        }
        self.assertEqual(set(cases), set(self.inputs['individual_changes_after_valid_opt_in']))
        for case, (code, detail, racks) in cases.items():
            with self.subTest(case=case), transaction.atomic():
                self._change(plan, case)
                with boundary._observe_writes() as writes:
                    self._refusal(plan, 'rack_local_' + code, detail, racks)
                self.assertEqual(writes, [])
                transaction.set_rollback(True)

    def test_device_case_collision_preserves_counts_and_distinct_rack_namespace(self):
        plan = self._draft(local=True)
        # A rack and a host may share a name. Device labels retain their original case.
        physical._write(plan.naming_templates.get(device_category='rack'), pattern='H-{index:02d}')
        server = plan.naming_templates.get(device_category='server')
        physical._write(server, pattern='H-{index:02d}')
        self.assertEqual(update_plan_calculations(plan)['errors'], [])
        layout = resolve_rack_plan(plan)
        self.assertIn('H-01', [p.name for p in layout.placements])
        self.assertIn('H-01', [r.rack for r in layout.racks])
        # A server and a leaf would both occupy NetBox's device namespace.
        physical._write(server, pattern='L-{index:02d}')
        with boundary._observe_writes() as writes:
            self._refusal(plan, 'rack_local_conflict', 'duplicate name')
        self.assertEqual(writes, [])

    def test_invalid_spare_and_uplink_templates_cannot_count_as_capacity(self):
        plan = self._draft(local=True)
        self.assertEqual(update_plan_calculations(plan)['errors'], [])
        for key, name in [('l', 'E1/4'), ('a', 'E1/9'), ('m', 'E1/3')]:
            with self.subTest(key=key, name=name), transaction.atomic():
                device = physical._switch(plan, key).device_type_extension.device_type
                changed = InterfaceTemplate.objects.filter(device_type=device, name=name).update(name='E1/99')
                self.assertEqual(changed, 1)
                self._refusal(plan, 'rack_local_port', name)
                transaction.set_rollback(True)

    def test_data_override_cannot_understate_demand_or_borrow_management_ports(self):
        plan = self._draft(local=True)
        self.assertEqual(update_plan_calculations(plan)['errors'], [])
        physical._ports(plan, 'a', 'server', [1, 2, 3, 4, 5, 6])
        with boundary._observe_writes() as writes:
            self._refusal(plan, 'rack_local_capacity', 'frontend.*a-01.*7.*6')
        self.assertEqual(writes, [])

    def test_read_only_preview_renders_planned_devices_and_links_without_submission(self):
        plan = self._draft(local=True)
        page = self._preview(plan)
        self.assertFalse(plan.switch_classes.exclude(calculated_quantity=None).exists())
        tables = [boundary._cells(t) for t in boundary._nodes(page, 'table')]
        self.assertIn([
            ('Rack', 'Leaf', 'Position', 'Demand', 'Capacity', 'Free'),
            ('rack-00', 'l-01', 'U1 front', '3', '4', '1'),
            ('rack-01', 'l-02', 'U1 front', '3', '4', '1'),
            ('rack-02', 'l-03', 'U1 front', '1', '4', '3'),
        ], tables)
        self.assertIn([('Devices', '15'), ('Servers', '7'), ('Switches', '8'), ('Cables', '22')], tables)
        counts, = [t for t in tables if t and t[0] == ('Class', 'Calculated', 'Override', 'Effective')]
        self.assertCountEqual(counts[1:], [
            ('l', '3', '—', '3'), ('m', '2', '2', '2'), ('a', '1', '1', '1'), ('f', '1', '2', '2'),
        ])
        self.assertRegex(boundary._text(page), r'pooling would need 2.*one switch per occupied rack')
        for action in ('generate', 'generate_update'):
            self.assertEqual(list(boundary._generate_buttons(page, _url(plan, action))), [])

    def test_shortage_in_preview_and_recalculate_with_saved_result(self):
        plan = self._draft(local=True)
        plan.server_classes.update(quantity=4)
        self.assertEqual(update_plan_calculations(plan)['errors'], [])
        physical._ports(plan, 'l', 'oob', [1, 2])
        before = boundary._state()
        page = self._preview(plan)
        section, = [s for s in boundary._nodes(page, 'section') if dict(s.attributes).get('id') == 'rack-capacity']
        notice, = [boundary._text(n) for n in boundary._nodes(section, 'div')
                   if dict(n.attributes).get('role') == 'alert']
        self.assertIn('rack-00 needs 3 management ports on l/oob. Only 2 are available.', notice)
        self.assertNotIn('rack-01', notice)
        self.assertFalse(list(boundary._nodes(section, 'table')))
        response = self.client.post(_url(plan, 'recalculate'), follow=True)
        self.assertContains(response, notice)
        self.assertEqual(boundary._state(), before)


class RackOperatorDisplayTests(TestCase):
    """Rendered saved quantities and generation history are separate from a live proposal."""

    setUp = lifecycle.RackLocalLifecycleTests.setUp
    _plan = lifecycle.RackLocalLifecycleTests._plan
    _calculate = lifecycle.RackLocalLifecycleTests._calculate
    _choose = drafts.RackDraftTests._choose
    _read = boundary.RackPresentationTests._read
    _preview = boundary.RackPresentationTests._preview

    def _detail(self, plan):
        return self._read(plan.get_absolute_url(), 'netbox_hedgehog/topologyplan.html')

    def _switches(self, page):
        table, = [t for t in boundary._nodes(page, 'table')
                  if boundary._cells(t) and boundary._cells(t)[0][:2] == ('ID', 'Fabric Name')]
        return table

    def _check_saved(self, page, leaves, minimum):
        table = self._switches(page)
        header, *rows = boundary._cells(table)
        self.assertEqual({row[0]: (row[-3], row[-1]) for row in rows}, {
            'l': (leaves, leaves), 'm': (minimum, '2'), 'a': ('1', '1'), 'f': ('1', '2'),
        })
        self.assertEqual(header[-3:], ('Saved calculation', 'Override', 'Effective (saved inputs)'))
        caption, = boundary._nodes(table, 'caption')
        self.assertIn('Saved quantities may be out of date', boundary._text(caption))
        self.assertIn('Calculate design', boundary._text(caption))

    def test_failed_recalculation_keeps_prior_counts_labelled_after_relogin(self):
        plan = self._plan('R2', local=True)
        self._calculate(plan, 3)
        # Four hosts at 3+1 need two leaves, but the first cannot serve three ports.
        physical._write(plan.server_classes.get(), quantity=4)
        self._check_saved(self._detail(plan), '3', '2')  # Edit alone, before any failed POST.
        physical._ports(plan, 'l', 'oob', [1, 2])
        before = boundary._state()
        notice = 'rack-00 needs 3 management ports on l/oob. Only 2 are available.'
        failed = self.client.post(_url(plan, 'recalculate'), follow=True)
        self.assertContains(failed, notice)
        self.assertEqual(boundary._state(), before)
        self.client.logout()
        self.client.force_login(self.user)
        page = self._detail(plan)
        self.assertNotIn(notice, boundary._text(page))  # No transient POST message left.
        self.assertIn(notice, boundary._text(self._preview(plan)))
        self._check_saved(page, '3', '2')

    def test_corrected_preview_precedes_saving_fresh_quantities(self):
        plan = self._plan('R2', local=True)
        self._calculate(plan, 3)
        physical._write(plan.server_classes.get(), quantity=4)
        physical._ports(plan, 'l', 'oob', [1, 2])
        self.assertContains(self.client.post(_url(plan, 'recalculate'), follow=True),
                            'rack-00 needs 3 management ports')
        physical._ports(plan, 'l', 'oob', [1, 2, 3])
        preview = self._preview(plan)
        self.assertNotIn('rack-00 needs', boundary._text(preview))
        self.assertIn(('l', '2', '—', '2'), boundary._cells(preview))
        self.assertIn(('Cables', '14'), boundary._cells(preview))
        self.assertEqual(physical._switch(plan, 'l').calculated_quantity, 3)
        self._calculate(plan, 2)
        page = self._detail(plan)
        self.assertNotIn('rack-00 needs', boundary._text(page))
        self._check_saved(page, '2', '1')

    def test_never_generated_draft_can_report_absence(self):
        plan = self._plan('R2', local=True)
        page = boundary._text(self._preview(plan))
        self.assertIn('No previous generation detected', page)
        self.assertNotIn('Sync unknown', page)
        self.assertNotIn('Previous pooled generation', page)

    def test_private_attempt_without_state_cannot_report_absence(self):
        from .test_rack_local_storage import _attempt

        plan = self._plan('R2', local=True)
        _attempt(plan)
        self.assertFalse(GenerationState.objects.filter(plan=plan).exists())
        for page in (self._detail(plan), self._preview(plan)):
            text = boundary._text(page)
            self.assertNotIn('No previous generation detected', text)
            self.assertIn('Sync unknown', text)
            self.assertNotIn('Previous pooled generation', text)
            self.assertFalse(list(boundary._generate_buttons(page, _url(plan, 'generate'))))

    def test_pooled_success_after_opt_in(self):
        plan = self._plan('R2', local=False)
        self._calculate(plan, 2)
        table = self._switches(self._detail(plan))
        self.assertEqual(boundary._cells(table)[0][-3:], ('Calculated', 'Override', 'Effective'))
        self.assertNotIn('Saved quantities may be out of date', boundary._text(table))
        self.assertRedirects(self.client.post(_url(plan, 'generate')), plan.get_absolute_url(),
                             fetch_redirect_response=False)
        states = GenerationState.objects.filter(plan=plan)
        self.assertEqual(states.get().status, 'generated')
        self._choose(plan, lifecycle.LOCAL)
        for page in (self._detail(plan), self._preview(plan)):
            text = boundary._text(page)
            self.assertIn('Previous pooled generation', text)
            self.assertNotIn('No previous generation detected', text)
            self.assertNotIn('Sync unknown', text)

        # Keep the real snapshot intact. Status alone must prevent a success claim.
        for status in ('dirty', 'queued', 'in_progress', 'failed'):
            with self.subTest(status=status):
                self.assertEqual(states.update(status=status), 1)
                text = boundary._text(self._preview(plan))
                self.assertIn('Sync unknown', text)
                self.assertNotIn('Previous pooled generation', text)
                self.assertNotIn('No previous generation detected', text)

    def test_opted_out_history_does_not_promise_atomic_pooled_calculation(self):
        from .test_rack_local_storage import _decision

        plan = self._plan('R2', local=True)
        self._calculate(plan, 3)
        self._choose(plan, '')
        _decision(plan, connection_id=plan.server_classes.get().connections.get(connection_id='management').pk)
        page = self._detail(plan)
        self.assertIn('Sync unknown', boundary._text(page))
        table = self._switches(page)
        self.assertIn('Saved quantities may be out of date', boundary._text(table))
        self.assertIn('after edits or calculation errors', boundary._text(table))
        self.assertNotIn('A failed calculation keeps the previous values', boundary._text(table))

    def test_state_timestamp_is_not_evidence_of_a_successful_build(self):
        plan = self._plan('R2', local=True)
        state = GenerationState.objects.create(plan=plan, snapshot={}, device_count=0, interface_count=0,
                                               cable_count=0)
        for status in ('generated', 'queued', 'in_progress', 'failed'):
            with self.subTest(status=status):
                GenerationState.objects.filter(pk=state.pk).update(status=status)
                text = boundary._text(self._preview(plan))
                self.assertIn('Sync unknown', text)
                self.assertNotIn('No previous generation detected', text)
                self.assertNotIn('Previous pooled generation', text)
