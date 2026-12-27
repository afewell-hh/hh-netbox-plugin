"""DIET-827 first RED tranche. See #827 comments 8109524527 and 8109595266.

Only persisted operator input may drive the downstream checks. A failure marked
BLOCKED does not establish anything about the allocator or generated inventory.
"""
from html.parser import HTMLParser

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from dcim.models import Device, Rack

from netbox_hedgehog.services.device_generator import DeviceGenerator
from netbox_hedgehog.utils.topology_calculations import update_plan_calculations

from .rack_local_fixture import build_legacy_plan
from .test_rack_local_contract import (
    FRONTEND, HOSTS, LOCAL, MGMT_UPLINKS, PhysicalChecks, _export, _inventory_edges,
)


class _Select(HTMLParser):
    """Read enabled options from the named native select on the rendered page."""

    def __init__(self, page, name):
        super().__init__()
        self.name = name
        self.inside = False
        self.options = []
        self.control_count = 0
        self.in_option = False
        self.feed(page.content.decode())
        self.close()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'select':
            self.inside = attrs.get('name') == self.name and 'disabled' not in attrs
            if self.inside:
                self.control_count += 1
        if self.inside and tag == 'option':
            self.in_option = 'disabled' not in attrs
            if self.in_option:
                self.options.append([attrs.get('value'), 'selected' in attrs, ''])

    def handle_data(self, data):
        if self.in_option:
            self.options[-1][2] += data

    def handle_endtag(self, tag):
        if tag in ('option', 'select'):
            self.in_option = False
        if tag == 'select':
            self.inside = False


class RackLocalOperatorTests(PhysicalChecks, TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_user(
            username='operator-827', is_staff=True, is_superuser=True,
        ))
        self.add = reverse('plugins:netbox_hedgehog:planserverconnection_add')

    def _open(self, case):
        self.plan = build_legacy_plan(case, omit_management=True)
        self.server = self.plan.server_classes.get()
        self.assertEqual(list(self.server.connections.values_list('connection_id', flat=True)), ['frontend'])
        detail = self.client.get(self.server.get_absolute_url())
        self.assertContains(detail, f'{self.add}?server_class={self.server.pk}')
        response = self.client.get(self.add, {'server_class': self.server.pk})
        self.assertContains(response, 'l/oob')
        self.assertContains(response, 'mgmt')
        self.zone = self.plan.switch_classes.get(switch_class_id='l').port_zones.get(zone_type='oob')
        self.nic = self.server.nics.get(nic_id='mgmt')
        return response

    def _submit(self, case, choice):
        page = self._open(case)
        hidden = {field.html_name: field.value() for field in page.context['form'].hidden_fields()
                  if field.value() is not None}
        return self.client.post(self.add, {
            **hidden, 'server_class': self.server.pk, 'connection_id': 'management',
            'nic': self.nic.pk, 'port_index': 0, 'ports_per_connection': 1,
            'hedgehog_conn_type': 'unbundled', 'distribution': 'same-switch',
            'port_type': 'ipmi', 'speed': 1, 'target_zone': self.zone.pk, 'rack_policy': choice,
        })

    def _saved(self, case, *, downstream=False):
        response = self._submit(case, 'one-local')
        self.assertEqual(response.status_code, 302, 'valid contextual management submission refused')
        rows = self.server.connections.filter(connection_id='management')
        self.assertEqual(rows.count(), 1)
        saved = rows.get()
        self.assertEqual((saved.target_zone_id, saved.nic_id, saved.port_index, saved.port_type),
                         (self.zone.pk, self.nic.pk, 0, 'ipmi'))
        message = 'one-local was not persisted after a successful management POST'
        if downstream:
            message = f'BLOCKED {case} before calculation. {message}'
        self.assertEqual(getattr(saved, 'rack_policy', None), 'one-local', message)
        self.assertEqual(getattr(self.server.connections.get(connection_id='frontend'), 'rack_policy', None), '')
        return saved

    def test_add_offers_existing_and_local_distribution(self):
        page = self._open('R2')
        # Establish that this reader sees a real existing option on the same form.
        self.assertIn('same-switch', [v for v, _, _ in _Select(page, 'distribution').options])
        select = _Select(page, 'rack_policy')
        self.assertEqual(select.control_count, 1, 'missing or ambiguous rack policy control in Add')
        self.assertCountEqual([(v, label.strip()) for v, _, label in select.options], [
            ('', 'Existing distribution'), ('one-local', 'One switch in each occupied rack'),
        ])
        # A native select defaults to the first option if none is marked selected.
        selected = [v for v, marked, _ in select.options if marked]
        self.assertEqual(selected or [select.options[0][0]], [''])

    def test_post_persists_and_reopens_only_the_management_choice(self):
        saved = self._saved('R2')
        edit = reverse('plugins:netbox_hedgehog:planserverconnection_edit', kwargs={'pk': saved.pk})
        page = self.client.get(edit)
        self.assertEqual(page.status_code, 200)
        select = _Select(page, 'rack_policy')
        self.assertEqual(select.control_count, 1)
        self.assertEqual([v for v, selected, _ in select.options if selected], ['one-local'])
        self.assertContains(self.client.get(saved.get_absolute_url()), 'One switch in each occupied rack')

    def test_unknown_policy_is_rejected_without_saving(self):
        response = self._submit('R2', 'unknown-827')
        self.assertEqual(
            (response.status_code, list(self.server.connections.order_by('connection_id')
                                        .values_list('connection_id', flat=True))),
            (200, ['frontend']), 'unknown policy must leave the draft unchanged',
        )
        self.assertIn('rack_policy', response.context['form'].errors)

    def test_r2_local_management_with_shared_frontend(self):
        self._saved('R2', downstream=True)
        result = update_plan_calculations(self.plan)
        self.assertEqual(result['errors'], [])
        self.assertEqual({k: v['effective'] for k, v in result['summary'].items()},
                         {'l': 3, 'm': 2, 'a': 1, 'f': 2})
        self.assertEqual(result['summary']['l']['calculated'], 3)
        DeviceGenerator(self.plan).generate_all()
        expected = LOCAL + MGMT_UPLINKS + FRONTEND
        document, csv_edges = _export(self.plan)
        self.assert_edges(_inventory_edges(document), expected)
        self.assert_edges(csv_edges, expected)
        self.assert_terminations(self.plan, expected)
        placements = (
            [(h, rack, u, 'front') for h, (rack, u, *_) in HOSTS.items()] +
            [('l-01', 'rack-00', 1, 'front'), ('l-02', 'rack-01', 1, 'front'),
             ('l-03', 'rack-02', 1, 'front')] +
            [(name, None, None, None) for name in ('a-01', 'm-01', 'm-02', 'f-01', 'f-02')]
        )
        self.assert_placements(document, placements)
        racks = list(Rack.objects.filter(custom_field_data__hedgehog_plan_id=str(self.plan.pk))
                     .values_list('name', 'pk'))
        self.assertCountEqual([name for name, _ in racks], ['rack-00', 'rack-01', 'rack-02'])
        rack_ids = dict(racks)
        self.assertCountEqual(
            [(name, rack_id, u, face or None) for name, rack_id, u, face in
             Device.objects.filter(custom_field_data__hedgehog_plan_id=str(self.plan.pk))
             .values_list('name', 'rack_id', 'position', 'face')],
            [(name, rack_ids[rack] if rack else None, u, face) for name, rack, u, face in placements],
        )

    def test_n2_cannot_borrow_a_free_port_from_the_next_rack(self):
        self._saved('N2', downstream=True)
        switches = self.plan.switch_classes

        def counts():
            return list(switches.order_by('pk').values_list('pk', 'calculated_quantity', 'override_quantity'))

        before = counts()
        result = update_plan_calculations(self.plan)
        self.assertEqual(len(result['errors']), 1, result)
        error = result['errors'][0]
        expected = {
            'code': 'rack_local_capacity', 'switch_class': 'l', 'fabric': 'management',
            'zone': 'oob', 'rack': 'rack-00', 'required': 3, 'available': 2,
        }
        self.assertEqual({k: error.get(k) for k in expected}, expected)
        self.assertIs(type(error['required']), int)
        self.assertIs(type(error['available']), int)
        self.assertIn('rack-00', error.get('error', ''))
        self.assertEqual(result['summary'], {})
        self.assertEqual(counts(), before)
