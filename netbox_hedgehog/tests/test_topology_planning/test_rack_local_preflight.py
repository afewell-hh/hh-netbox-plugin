"""#827 planned physical connections and inventory checks before any writer exists."""
from django.contrib.messages import ERROR, get_messages
from django.db import transaction
from django.test import TestCase

from dcim.models import Cable, CableTermination, Device, DeviceRole, Interface, Rack, RackReservation, Site

from netbox_hedgehog.services.device_generator import DeviceGenerator

from . import test_rack_local_boundaries as boundary
from . import test_rack_local_drafts as drafts
from . import test_rack_local_lifecycle as lifecycle
from . import test_rack_local_physical as physical
from .test_rack_local_authoring import LOCAL as POLICY, _second_draft
from .test_rack_local_contract import FRONTEND, LOCAL, MGMT_UPLINKS
from .test_rack_local_identity import LOCAL_POSITIONS
from .test_rack_local_lifecycle import _dispatch, _url
from .test_rack_local_safety import SafetyChecks, _observe


class RackPreflightTests(SafetyChecks, TestCase):
    setUp = lifecycle.RackLocalLifecycleTests.setUp
    _plan = lifecycle.RackLocalLifecycleTests._plan
    _choose = drafts.RackDraftTests._choose
    _read = boundary.RackPresentationTests._read
    _preview = boundary.RackPresentationTests._preview

    def _page(self):
        with _observe('__init__') as writer:
            page = self._preview(self.plan)
        writer.assert_not_called()
        return page

    def _check_tables(self, positions, management, frontend):
        page = self._page()
        tables = [boundary._cells(t) for t in boundary._nodes(page, 'table')]
        devices, = [t for t in tables if t and t[0] == ('Device', 'Rack', 'Position')]
        self.assertCountEqual(devices[1:], [
            (name, rack or '—', f'U{u} {face}' if rack else '—') for name, rack, u, face in positions
        ])
        locations = {name: f'{rack} U{u} {face}' if rack else 'Unmounted' for name, rack, u, face in positions}
        cables, = [t for t in tables if t and t[0] == ('Fabric', 'From', 'From position', 'To', 'To position')]
        expected = [(fabric, a, locations[a.split('/')[0]], b, locations[b.split('/')[0]])
                    for fabric, pairs in [('management', management), ('frontend', frontend)] for a, b in pairs]
        self.assertCountEqual(cables[1:], expected)
        self.assertEqual(len({r[i] for r in cables[1:] for i in (1, 3)}), 2 * len(expected))
        self.assertFalse(list(boundary._generate_buttons(page, _url(self.plan, 'generate'))))

    def test_actual_html_binds_every_mount_and_both_ends_before_calculation(self):
        self.plan = self._plan('R2', local=True)
        self._check_tables(LOCAL_POSITIONS, LOCAL + MGMT_UPLINKS, FRONTEND)
        self.assertFalse(self.plan.switch_classes.exclude(calculated_quantity=None).exists())

    def test_expanded_rack_name_must_fit_before_writing(self):
        self.plan = self._plan('R2', local=True)
        template = self.plan.naming_templates.filter(device_category='rack')
        self.assertEqual(template.update(pattern='r' * 99 + '{index:02d}'), 1)
        self.assertIn('rack name exceeds 100 characters', boundary._text(self._page()))
        self._refused('rack name exceeds 100 characters')

    def test_ten_unpadded_leaf_positions_and_spine_ports(self):
        self.plan = self._plan('R2', local=True)
        physical._ordering_draft(self.plan, physical._inputs()['ordering'])
        positions = [(f'{prefix}-{n}', f'rack-{idx}', u, 'front')
                     for idx, n, _, _ in physical.ORDER for prefix, u in [('h', 42), ('l', 1)]]
        positions.extend((key, None, None, None) for key in ('a-1', 'm-1', 'm-2', 'f-1', 'f-2'))
        pairs = physical._ten_edges(True)
        self._check_tables(positions, [p for p in pairs if not p[1].startswith(('a-', 'f-'))],
                           [p for p in pairs if p[1].startswith(('a-', 'f-'))])

    def _existing(self):
        self.plan = self._plan('R2', local=False)
        self._calculate(self.plan, 2)
        self.assertRedirects(self.client.post(_url(self.plan, 'generate')), self.plan.get_absolute_url(),
                             fetch_redirect_response=False)
        self.assertEqual(self._owned_racks().count(), 3)
        self._choose(self.plan, POLICY)
        self.assertIn('No inventory conflicts found', boundary._text(self._page()))

    def _refused(self, cause):
        def evidence():
            return boundary._state(), lifecycle._rows(CableTermination, RackReservation)

        before = evidence()
        for action in ('generate', 'generate_update'):
            with self.captureOnCommitCallbacks(execute=False) as callbacks, _observe('__init__') as writer:
                response = self.client.post(_url(self.plan, action), follow=True)
            self.assertEqual(_dispatch(callbacks), [])
            writer.assert_not_called()
            errors = [str(m) for m in get_messages(response.wsgi_request) if m.level == ERROR]
            self.assertEqual(len(errors), 1, errors)
            self.assertIn(cause, errors[0])
            self.assertContains(response, cause)
            self.assertEqual(evidence(), before)

    def test_n2_on_both_entry_points_reports_the_only_shortage(self):
        self.plan = self._plan('N2', local=True)
        self._refused('rack-00 needs 3 management ports on l/oob. Only 2 are available.')

    def test_owned_replacement_then_foreign_occupant_on_removed_rack(self):
        self._existing()
        self.plan.server_classes.update(quantity=6)
        rack = self._owned_racks().get(name='rack-02')
        host = rack.devices.get(name='h-07')
        for fields in ({}, {'hedgehog_plan_id': str(self.plan.pk)}):
            with self.subTest(fields=fields), transaction.atomic():
                Device.objects.create(name='manual-827', device_type=host.device_type, role=host.role,
                                      site=rack.site, rack=rack, position=10, face='front',
                                      status='active', custom_field_data=fields)
                self.assertIn('foreign occupant', boundary._text(self._page()))
                self._refused('foreign occupant')
                transaction.set_rollback(True)

    def test_reservation_unowned_cable_and_rebound_site(self):
        self._existing()
        rack = self._owned_racks().get(name='rack-00')
        with transaction.atomic():
            RackReservation.objects.create(rack=rack, units=[5], user=self.user, description='Reserved')
            self.assertIn('reservation', boundary._text(self._page()))
            self._refused('reservation')
            transaction.set_rollback(True)
        with transaction.atomic():
            cable = Cable.objects.filter(custom_field_data__hedgehog_plan_id=str(self.plan.pk)).first()
            cable.tags.clear()
            self.assertIn('cable', boundary._text(self._page()))
            self._refused('cable')
            transaction.set_rollback(True)
        with transaction.atomic():
            # Preserve Interface.cable and both endpoint counts. Change just
            # the real termination to an unused port on another device.
            original = Interface.objects.get(device__name='h-01', name='mgmt-p0')
            other = Interface.objects.get(device__name='a-01', name='E1/8')
            self.assertIsNone(other.cable_id)
            end = CableTermination.objects.filter(cable_id=original.cable_id, termination_id=original.pk)
            self.assertEqual(end.update(termination_id=other.pk), 1)
            original.refresh_from_db()
            other.refresh_from_db()
            self.assertIsNotNone(original.cable_id)
            self.assertIsNone(other.cable_id)
            self.assertIn('inconsistent terminations', boundary._text(self._page()))
            self._refused('inconsistent terminations')
            transaction.set_rollback(True)
        with transaction.atomic():
            # Keep a real cable and both terminations intact, but remove the
            # unmounted endpoint device from the plan's cleanup set.
            shared = Device.objects.get(name='a-01')
            shared.custom_field_data = {}
            shared.save()
            self.assertIn('cable crosses', boundary._text(self._page()))
            self._refused('cable crosses')
            transaction.set_rollback(True)
        Site.objects.filter(pk=rack.site_id).update(slug='old-destination')
        Site.objects.create(name='New destination', slug=DeviceGenerator.DEFAULT_SITE_SLUG)
        self.assertIn('destination site', boundary._text(self._page()))
        self._refused('destination site')

    def test_device_collision_and_unowned_orphan_do_not_become_replacements(self):
        self.plan = self._plan('R2', local=True)
        site, _ = Site.objects.get_or_create(slug=DeviceGenerator.DEFAULT_SITE_SLUG, defaults={'name': 'Target'})
        other = Rack.objects.create(site=site, name='retired', status='active',
                                    custom_field_data={'hedgehog_plan_id': str(self.plan.pk)})
        self.assertIn('ownership tag', boundary._text(self._page()))
        self._refused('ownership tag')
        other.custom_field_data = {}
        other.save()
        role = DeviceRole.objects.create(name='Manual', slug='manual-827')
        Device.objects.create(name='h-06', device_type=self.plan.server_classes.get().server_device_type,
                              role=role, site=site, status='active')
        self.assertIn('device name', boundary._text(self._page()))
        self._refused('device name')

    def test_device_case_collision_is_site_scoped_and_private(self):
        self.plan = self._plan('R2', local=True)
        self.other = _second_draft(self.plan).plan
        site = Site.objects.create(slug=DeviceGenerator.DEFAULT_SITE_SLUG, name='Target')
        elsewhere = Site.objects.create(slug='elsewhere', name='Elsewhere')
        attrs = dict(name='H-06', role=DeviceRole.objects.create(name='Manual', slug='manual-827'),
                     device_type=self.plan.server_classes.get().server_device_type, status='active')
        Device.objects.create(site=elsewhere, **attrs)
        self.assertIn('No inventory conflicts found', boundary._text(self._page()))
        Device.objects.create(site=site, **attrs)
        conflict = 'A planned device name is already in use'
        text = boundary._text(self._page())
        self.assertIn(conflict, text)
        self.assertNotIn('No inventory conflicts found', text)
        self.assertNotIn('H-06', text)
        self._refused(conflict)
        self._actor(rights=())
        text = boundary._text(self._page())
        self.assertIn('Live inventory was not checked', text)
        self.assertNotIn(conflict, text)
        for action in ('generate', 'generate_update'):
            self.assertEqual(self.client.post(_url(self.plan, action)).status_code, 403)

    def test_case_collision_within_plan_blocks_preview_and_both_submissions(self):
        self.plan = self._plan('R2', local=True)
        template = self.plan.naming_templates.get(device_category='server')
        physical._write(template, pattern='L-{index:02d}')
        text = boundary._text(self._page())
        self.assertIn('duplicate name', text)
        self.assertNotIn('No inventory conflicts found', text)
        self._refused('duplicate name')

    def test_change_only_planner_sees_plan_but_no_inventory_diagnostics(self):
        self.plan = self._plan('R2', local=True)
        self.other = _second_draft(self.plan).plan
        site, _ = Site.objects.get_or_create(slug=DeviceGenerator.DEFAULT_SITE_SLUG, defaults={'name': 'Target'})
        Rack.objects.create(site=site, name='rack-00', status='active')
        self.assertIn('rack name', boundary._text(self._page()))
        self._actor(rights=())
        text = boundary._text(self._page())
        self.assertIn('Live inventory was not checked', text)
        self.assertNotIn('rack name', text)
        self.assertIn('h-06/mgmt-p0', text)

    def test_out_of_scope_planner_cannot_view_placement(self):
        self.plan = self._plan('R2', local=True)
        self.other = _second_draft(self.plan).plan
        self._actor(other=True)
        response = self.client.get(_url(self.plan, 'generate'))
        self.assertEqual(response.status_code, 403)
        self.assertNotContains(response, 'h-06/mgmt-p0', status_code=403)
