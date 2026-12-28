"""#827 · real HTTP reads, rollback-only inventory and synthetic holds (8136942341)."""
from contextlib import contextmanager
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase
from django.test.html import parse_html

from core.models import Job
from dcim.models import Device, Rack
from users.models import ObjectPermission

from netbox_hedgehog.models.topology_planning import (
    GenerationState, PlanLocalityRange, RackAcceptance, RackAttempt, RackOptOut, TopologyPlan,
)
from netbox_hedgehog.services.device_generator import DeviceGenerator

from . import test_managed_fabric_export as native
from . import test_rack_local_recovery as recovery
from .test_rack_local_boundaries import _cells, _nodes, _observe_writes, _text
from .test_rack_local_lifecycle import _rows, _url
from .test_rack_local_storage import _attempt
from .test_rack_local_transaction import _observe_effects


def _grant(user, model, pk, *actions):
    grant = ObjectPermission.objects.create(
        name=f'{model.__name__}-{pk}-{actions}', actions=list(actions), constraints={'pk': pk},
    )
    grant.object_types.add(ContentType.objects.get_for_model(model))
    grant.users.add(user)
    return grant


@contextmanager
def _read_only(test):
    def stored():
        return {**recovery._stored(), **_rows(RackAttempt, RackAcceptance, RackOptOut)}

    before = stored()
    with _observe_writes() as writes, _observe_effects(test) as registered:
        yield
    test.assertEqual(writes, [])
    registered.assert_not_called()
    after = stored()
    test.assertEqual([key for key in before if before[key] != after[key]], [])


def _absent(test, response, *names):
    test.assertNotIn('Content-Disposition', response)
    for name in names:
        test.assertNotIn(name, str(response.headers))
        test.assertNotIn(name, response.content.decode(), f'Unexpected disclosure of {name!r}')


class PlanVisibilityTests(TestCase):
    setUpTestData = classmethod(recovery.RackRecoveryTests.setUpTestData.__func__)

    def setUp(self):
        self.user = get_user_model().objects.create_user(username='rack-reader')
        self.client.force_login(self.user)
        self.view = _grant(self.user, TopologyPlan, self.plan.pk, 'view')
        self.cell = self.plan.locality_ranges.select_related('rack', 'switch').first()
        self.grants = {model: _grant(self.user, model, obj.pk, 'view') for model, obj in (
            (PlanLocalityRange, self.cell), (Rack, self.cell.rack), (Device, self.cell.switch),
        )}
        self.states = GenerationState.objects.filter(plan=self.plan)

    def _page(self):
        page = self.client.get(self.plan.get_absolute_url())
        self.assertContains(page, 'Rack Locality')
        self.assertNotContains(page, 'id="calculate-design-form"')
        return page

    def _locality(self):
        # The ordinary plan BOM has its own plan-view permission contract.
        root = parse_html(self._page().content.decode())
        card, = [div for div in _nodes(root, 'div') if 'card' in dict(div.attributes).get('class', '').split()
                 and any(_text(h) == 'Rack Locality' for h in _nodes(div, 'h5'))]
        return _cells(card)

    def test_locality_requires_each_live_object_grant(self):
        for model, grant in self.grants.items():
            with self.subTest(revoke=model.__name__):
                with _read_only(self):
                    header, row = self._locality()
                    self.assertEqual((header[0], header[2]), ('Rack', 'Switch'))
                    self.assertEqual((row[0], row[2]), (self.cell.rack.name, self.cell.switch.name))
                grant.users.remove(self.user)
                try:
                    with _read_only(self):
                        self.assertEqual(self._locality(), [])
                finally:
                    grant.users.add(self.user)

    def test_visible_foreign_endpoints_do_not_belong_to_this_plan(self):
        foreign = self.other.locality_ranges.first()
        for field in ('rack', 'switch'):
            obj = getattr(foreign, field)
            self.assertEqual(obj.custom_field_data['hedgehog_plan_id'], str(self.other.pk))
            _grant(self.user, type(obj), obj.pk, 'view')
            with self.subTest(endpoint=field):
                self.assertTrue(type(obj).objects.restrict(get_user_model().objects.get(pk=self.user.pk), 'view')
                                .filter(pk=obj.pk).exists())
                self.assertEqual(PlanLocalityRange.objects.filter(pk=self.cell.pk).update(**{field: obj}), 1)
                try:
                    with _read_only(self):
                        self.assertEqual(self._locality(), [])
                finally:
                    PlanLocalityRange.objects.filter(pk=self.cell.pk).update(**{field: getattr(self.cell, field)})

    def test_foreign_zone_cannot_supply_a_label_to_a_visible_range(self):
        zone = self.other.locality_ranges.first().zone
        type(zone).objects.filter(pk=zone.pk).update(zone_name='other-zone-canary')
        PlanLocalityRange.objects.filter(pk=self.cell.pk).update(zone=zone)
        with _read_only(self):
            _absent(self, self._page(), 'other-zone-canary')

    def test_failure_report_never_resolves_a_foreign_connection(self):
        other = self.other.server_classes.get().connections.get(connection_id='management')
        type(other).objects.filter(pk=other.pk).update(connection_id='other-connection-canary')
        self.states.update(status='failed', mismatch_report={'mismatches': [{'connection_id': other.pk}]})
        with _read_only(self):
            page = self._page()
            self.assertContains(page, f'#{other.pk}')
            _absent(self, page, 'other-connection-canary', other.get_absolute_url())

        _attempt(self.plan)
        with _read_only(self):
            held = self._page()
            self.assertFalse(held.context['show_failure_report'])
            _absent(self, held, 'other-connection-canary', other.get_absolute_url())

    def _draft(self):
        rows = self.plan.server_classes.get().connections.filter(connection_id='management')
        self.assertEqual(rows.update(rack_policy=recovery.LOCAL), 1)

    def test_draft_does_not_link_a_previous_job_or_suggest_retry(self):
        self._draft()
        job = Job.objects.create(object_type=ContentType.objects.get_for_model(self.plan),
                                 object_id=self.plan.pk, name='previous-job', job_id=uuid4(), user=self.user)
        for status, owner in (('failed', job), ('queued', job), ('in_progress', job), ('queued', None)):
            self.states.update(status=status, job=owner, mismatch_report={'bay_errors': [{'hint': 'old-hint'}]})
            with self.subTest(status=status, owner=owner is not None), _read_only(self):
                page = self._page()
                self.assertContains(page, 'Rack-local draft')
                _absent(self, page, job.get_absolute_url(), 'old-hint', 'to start a new job', 'data-existing-devices')

    def test_draft_hides_prior_placement_without_implying_an_empty_rack(self):
        self._draft()
        with _read_only(self):
            page = self._page()
            self.assertContains(page, 'one management switch per occupied rack')
            self.assertContains(page, 'Previous pooled generation')
            self.assertContains(page, '14 devices')
            self.assertContains(page, '20 cables')
            _absent(self, page, self.cell.rack.name, self.cell.switch.name, 'No rack-locality ranges')

    def test_draft_does_not_promote_an_incomplete_previous_snapshot(self):
        self._draft()
        self.states.update(snapshot={})
        with _read_only(self):
            page = self._page()
            self.assertContains(page, 'Sync unknown')
            _absent(self, page, 'Previous pooled generation', self.cell.rack.name)

    def test_saved_marker_alone_protects_job_and_diagnostics(self):
        job = Job.objects.create(object_type=ContentType.objects.get_for_model(self.plan),
                                 object_id=self.plan.pk, name='job-canary', job_id=uuid4(), user=self.user)
        self.states.update(status='failed', job=job, mismatch_report={
            'mismatches': [{'server_device': 'server-canary'}],
            'bay_errors': [{'hint': 'bay-canary'}],
        })
        with _read_only(self):
            page = self._page()
            for name in ('server-canary', 'bay-canary', job.get_absolute_url()):
                self.assertContains(page, name)
        self.states.update(snapshot={**self.original, 'rack_local_v1': None})
        with _read_only(self):
            page = self._page()
            self.assertContains(page, 'Sync unknown')
            _absent(self, page, 'server-canary', 'bay-canary', job.get_absolute_url(), self.cell.rack.name)

    def test_attempt_only_suppresses_failed_report_and_ranges(self):
        _attempt(self.plan)
        self.states.update(status='failed', mismatch_report={'bay_errors': [{'hint': 'private-bay-canary'}]})
        with _read_only(self):
            page = self._page()
            self.assertContains(page, 'Sync unknown')
            _absent(self, page, 'private-bay-canary', self.cell.rack.name, self.cell.switch.name)

    def test_bom_needs_view_and_yaml_needs_change_independently(self):
        change = _grant(self.user, TopologyPlan, self.plan.pk, 'change')
        for lost in (self.view, change):
            lost.users.remove(self.user)
            try:
                for action in recovery.HTTP:
                    with self.subTest(revoked=lost.actions, action=action), _read_only(self):
                        response = self.client.get(_url(self.plan, action))
                        if lost == (change if action == 'export' else self.view):
                            self.assertEqual(response.status_code, 403)
                            _absent(self, response, self.cell.rack.name, self.cell.switch.name)
                        else:
                            self.assertEqual(response.status_code, 200)
                            self.assertIn('attachment', response['Content-Disposition'])
            finally:
                lost.users.add(self.user)

    def test_downloads_recheck_plan_and_hold_on_each_request(self):
        change = _grant(self.user, TopologyPlan, self.plan.pk, 'change')
        _grant(self.user, TopologyPlan, self.other.pk, 'view', 'change')
        with _read_only(self):
            for action in recovery.HTTP:
                response = self.client.get(_url(self.plan, action))
                self.assertEqual(response.status_code, 200)
                self.assertIn('attachment', response['Content-Disposition'])
        _attempt(self.plan)
        with _read_only(self):
            page = self._page_for_editor()
            for action in recovery.HTTP:
                url = _url(self.plan, action)
                self.assertNotContains(page, url)
                response = self.client.get(url)
                self.assertContains(response, 'rack-local evidence', status_code=400)
                _absent(self, response, self.cell.rack.name, self.cell.switch.name, self.other.name)
        self.view.users.remove(self.user)
        change.users.remove(self.user)
        with _read_only(self):
            for action in ('detail', *recovery.HTTP, 'native_export'):
                with self.subTest(action=action):
                    response = self.client.get(_url(self.plan, action))
                    self.assertIn(response.status_code, (403, 404) if action == 'detail' else (403,))
                    _absent(self, response, self.plan.name, self.cell.rack.name, self.cell.switch.name,
                            'rack-local evidence', 'Sync unknown')

    def _page_for_editor(self):
        page = self.client.get(self.plan.get_absolute_url())
        self.assertContains(page, 'Sync unknown')
        self.assertContains(page, 'id="calculate-design-form"')
        return page


class NativeRequestTests(TestCase):
    # Reuse #825's full generated two-fabric selection without rediscovering its suite.
    setUpTestData = classmethod(native.NativeDownloadTest.setUpTestData.__func__)
    setUp = native.NativeDownloadTest.setUp
    download = native.NativeDownloadTest.download
    refuse = native.NativeDownloadTest.refuse

    def _open(self):
        self.view = _grant(self.user, TopologyPlan, self.plan.pk, 'view')
        self.change = _grant(self.user, TopologyPlan, self.plan.pk, 'change')
        with _read_only(self):
            page = self.client.get(self.url)
            self.assertEqual(page.status_code, 200)
            value, = [dict(node.attributes)['value'] for node in _nodes(parse_html(page.content.decode()), 'input')
                      if dict(node.attributes).get('name') == 'generation']
            self.assertEqual(value, str(self.data['generation']))
            self.data['generation'] = value
            return self.download()

    def test_replaced_generation_requires_new_form_even_for_identical_wiring(self):
        previous = self._open()
        DeviceGenerator(self.plan).generate_all()
        new = GenerationState.objects.get(plan=self.plan).pk
        self.assertNotEqual(str(new), self.data['generation'])
        with _read_only(self):
            self.refuse('Reopen')
            self.data['generation'] = new
            self.assertEqual(self.download(), previous)

    def test_change_alone_retains_native_access(self):
        expected = self._open()
        self.view.users.remove(self.user)
        with _read_only(self):
            self.assertEqual(self.client.get(self.url).status_code, 200)
            self.assertEqual(self.download(), expected)

    def test_private_history_after_open_blocks_fresh_get_and_old_post(self):
        self._open()
        _attempt(self.plan, destination={'site': 'private-site-canary'})
        with _read_only(self):
            for response in (self.client.get(self.url), self.client.post(self.url, self.data)):
                self.assertContains(response, 'rack-local evidence', status_code=400)
                _absent(self, response, 'private-site-canary', 'pilot-host-001')

    def test_lost_change_precedes_history_even_with_view_and_other_change(self):
        self._open()
        other = TopologyPlan.objects.create(name='Other-plan-canary')
        _grant(self.user, TopologyPlan, other.pk, 'change')
        self.change.users.remove(self.user)
        for held in (False, True):
            if held:
                _attempt(self.plan)
            with _read_only(self):
                page = self.client.get(self.plan.get_absolute_url())
                self.assertNotContains(page, self.url)
                for response in (self.client.get(self.url), self.client.post(self.url, self.data)):
                    self.assertEqual(response.status_code, 403)
                    _absent(self, response, self.plan.name, 'rack-local evidence', 'Reopen', 'pilot-host-001')
