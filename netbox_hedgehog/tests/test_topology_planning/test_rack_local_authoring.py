"""DIET-827 authoring RED. Decisions in issue comments 8109595266 and 8111159470.

All web edits start from a real form. Never synthesize a persisted policy.
BLOCKED marks an unexercised contract, not an independent product failure.
"""
from html.parser import HTMLParser

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils.html import escape

from dcim.models import Cable, Device, Rack
from users.models import ObjectPermission

from netbox_hedgehog.models.topology_planning import (
    GenerationState, PlanServerClass, PlanServerConnection, PlanServerNIC,
    PlanSwitchClass, SwitchPortZone, TopologyPlan,
)
from netbox_hedgehog.utils.topology_calculations import update_plan_calculations

from .rack_local_fixture import build_legacy_plan
from .test_rack_local_red import _Select


LOCAL = 'one-local'
STALE = r'(?i)refresh|reload|reselect|select again|reopen'
PREFIX = 'plugins:netbox_hedgehog:planserverconnection_'


class _HiddenInputs(HTMLParser):
    """Capture actual submitted scope values, including any future binding."""

    def __init__(self, response):
        super().__init__()
        self.values = {}
        self.inside = False
        self.actions = []
        self.feed(response.content.decode())
        self.close()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'form':
            self.inside = 'object-edit' in attrs.get('class', '').split() and attrs.get('method', '').lower() == 'post'
            if self.inside:
                self.actions.append(attrs.get('action', ''))
        if self.inside and tag == 'input' and attrs.get('type') == 'hidden' and 'disabled' not in attrs:
            if attrs.get('name') and 'value' in attrs:
                if attrs['name'] in self.values:
                    raise AssertionError(f"Ambiguous hidden value for {attrs['name']}")
                self.values[attrs['name']] = attrs['value']

    def handle_endtag(self, tag):
        if tag == 'form':
            self.inside = False


def _copy_to(obj, **changes):
    """Reuse the catalog, but give each plan its own complete R2 draft."""
    values = {field.attname: getattr(obj, field.attname) for field in obj._meta.concrete_fields
              if not field.primary_key and field.editable and field.name not in changes}
    other = type(obj)(**values, **changes)
    other.full_clean()
    other.save()
    return other


def _second_draft(source):
    other = TopologyPlan.objects.create(name='second-r2')
    for template in source.naming_templates.all():
        _copy_to(template, plan=other)
    server = _copy_to(source.server_classes.get(), plan=other)
    for nic in source.server_classes.get().nics.all():
        _copy_to(nic, server_class=server)
    for switch in source.switch_classes.all():
        alternate = _copy_to(switch, plan=other)
        for zone in switch.port_zones.all():
            _copy_to(zone, switch_class=alternate)
    _copy_to(source.server_classes.get().connections.get(connection_id='frontend'),
             server_class=server, nic=server.nics.get(nic_id='data'),
             target_zone=other.switch_classes.get(switch_class_id='a').port_zones.get(zone_type='server'))
    return server


def _management(server):
    return {
        'server_class': server.pk, 'connection_id': 'management',
        'nic': server.nics.get(nic_id='mgmt').pk, 'port_index': 0, 'ports_per_connection': 1,
        'hedgehog_conn_type': 'unbundled', 'distribution': 'same-switch', 'speed': 1, 'port_type': 'ipmi',
        'target_zone': server.plan.switch_classes.get(switch_class_id='l').port_zones.get(zone_type='oob').pk,
    }


def _stored():
    # Full persisted connection rows across both plans, including fields the form
    # may already have changed on its in-memory instance before returning errors.
    return list(PlanServerConnection.objects.order_by('pk').values())


def _side_effects():
    return (
        list(GenerationState.objects.order_by('pk').values()),
        list(PlanSwitchClass.objects.order_by('pk').values()),
        list(SwitchPortZone.objects.order_by('pk').values()),
        tuple(list(model.objects.order_by('pk').values_list('pk', flat=True)) for model in (Device, Rack, Cable)),
    )


class RackLocalAuthoringTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.plan = build_legacy_plan('R2', omit_management=True)
        cls.server = cls.plan.server_classes.get()
        cls.other = _second_draft(cls.plan)
        cls.zone = cls.plan.switch_classes.get(switch_class_id='l').port_zones.get(zone_type='oob')
        cls.add = reverse(PREFIX + 'add')
        cls.planner = get_user_model().objects.create_user(username='planner-827')
        permission = ObjectPermission.objects.create(
            name='827 connection author', actions=['view', 'add', 'change', 'delete'],
        )
        permission.object_types.add(ContentType.objects.get_for_model(PlanServerConnection))
        permission.users.add(cls.planner)
        view = ObjectPermission.objects.create(name='827 related objects', actions=['view'])
        for model in (TopologyPlan, PlanServerClass, PlanServerNIC, PlanSwitchClass, SwitchPortZone):
            view.object_types.add(ContentType.objects.get_for_model(model))
        view.users.add(cls.planner)

    def setUp(self):
        self.assertFalse(self.planner.is_superuser)
        self.client.force_login(self.planner)

    def _open(self, server, row=None):
        if row is None:
            url = f'{self.add}?server_class={server.pk}'
            page = self.client.get(url)
        else:
            url = reverse(PREFIX + 'edit', args=[row.pk])
            page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        form = page.context['form']
        self.assertEqual(str(form['server_class'].value()), str(server.pk))
        hidden = _HiddenInputs(page)
        self.assertEqual(hidden.actions, [''])
        data = hidden.values
        self.assertIn('csrfmiddlewaretoken', data)
        if row is None:
            data.update(_management(server))
        else:
            for name in _management(server):
                data[name] = form[name].value()
            data['connection_name'] = form['connection_name'].value() or ''
        data.pop('rack_policy', None)
        return url, data

    def _add(self, server, **changes):
        url, data = self._open(server)
        data.update(changes)
        before = _stored()
        effects = _side_effects()
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302)
        saved = server.connections.get(connection_id='management')
        self.assertEqual([r for r in _stored() if r['id'] != saved.pk], before)
        self.assertEqual(_side_effects(), effects)
        self.assertEqual({k: getattr(saved, k + '_id' if k in ('nic', 'server_class', 'target_zone') else k)
                          for k in _management(server)}, _management(server))
        return saved

    def _opted_in(self):
        saved = self._add(self.server, rack_policy=LOCAL)
        self.assertEqual(getattr(saved, 'rack_policy', None), LOCAL,
                         'BLOCKED requires a persisted opt-in from Add')
        return saved

    def _edit(self, row, choice, **changes):
        url, data = self._open(self.server, row)
        before = _stored()
        effects = _side_effects()
        response = self.client.post(url, {**data, 'rack_policy': choice, **changes})
        self.assertEqual(response.status_code, 302)
        row.refresh_from_db()
        self.assertEqual(getattr(row, 'rack_policy', None), choice, 'Edit dropped the submitted rack policy')
        for entry in before:
            if entry['id'] == row.pk:
                entry.update(rack_policy=choice, last_updated=row.last_updated, **changes)
        self.assertEqual(_stored(), before)
        self.assertEqual(_side_effects(), effects)
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        control = _Select(page, 'rack_policy')
        self.assertEqual(control.control_count, 1)
        self.assertCountEqual([v for v, _, _ in control.options], ['', LOCAL])
        selected = [v for v, marked, _ in control.options if marked]
        self.assertEqual(selected or [control.options[0][0]], [choice])

    def _reject(self, url, data, field, reason):
        before = _stored(), _side_effects()
        response = self.client.post(url, data)
        after = _stored(), _side_effects()
        changed = [(r['server_class_id'], r['connection_id'], r['connection_name'])
                   for r in after[0] if r not in before[0]]
        self.assertEqual((response.status_code, after == before), (200, True),
                         f'changed connection rows {changed}, other effects unchanged={after[1] == before[1]}')
        errors = response.context['form'].errors
        self.assertEqual(set(errors), {field}, errors)
        self.assertRegex(' '.join(errors[field]), reason)
        for message in errors[field]:
            self.assertContains(response, escape(message))

    def _quantity(self, expected):
        result = update_plan_calculations(self.plan)
        self.assertEqual(result['errors'], [])
        self.assertEqual(result['summary']['l']['calculated'], expected)
        self.assertEqual(result['summary']['l']['effective'], expected)
        self.assertEqual(self.plan.switch_classes.get(switch_class_id='l').calculated_quantity, expected)

    def test_legacy_omission_and_blank_both_pool(self):
        self._add(self.server)
        self._quantity(2)
        self._add(self.other, rack_policy='')
        result = update_plan_calculations(self.other.plan)
        self.assertEqual(result['errors'], [])
        self.assertEqual(result['summary']['l']['effective'], 2)

    def test_explicit_blank_storage(self):
        saved = self._add(self.server, rack_policy='')
        self.assertEqual(getattr(saved, 'rack_policy', None), '',
                         'BLOCKED canonical empty string requires a stored policy field')
        self.assertEqual(self.server.connections.get(connection_id='frontend').rack_policy, '')

    def test_activate_on_existing_legacy_edit(self):
        self._edit(self._add(self.server, rack_policy=''), LOCAL)
        self._quantity(3)

    def test_explicit_opt_out_then_reenable(self):
        row = self._opted_in()
        self._quantity(3)
        self._edit(row, '')
        self._quantity(2)
        self._edit(row, LOCAL)
        self._quantity(3)

    def test_omitted_edit_does_not_clear_or_rename(self):
        row = self._opted_in()
        url, data = self._open(self.server, row)
        self.assertNotIn('rack_policy', data)
        data['connection_name'] = 'should-not-save'
        self._reject(url, data, 'rack_policy', r'(?i)required|explicit|select|choose')

    def _frontend_refusal(self):
        row = self.server.connections.get(connection_id='frontend')
        url, data = self._open(self.server, row)
        self.assertEqual(str(data['nic']), str(self.server.nics.get(nic_id='data').pk))
        data.update(rack_policy=LOCAL, connection_name='should-not-save')
        self._reject(url, data, 'rack_policy', r'(?i)IPMI|management')

    def test_frontend_cannot_opt_in(self):
        self._add(self.server, rack_policy='')
        self._frontend_refusal()

    def test_frontend_cannot_inherit_active_management_rule(self):
        self._opted_in()
        self._frontend_refusal()

    def _narrow_access(self):
        self.assertEqual(self.zone.port_spec, '1,2,3,4')
        self.zone.port_spec = '1,2,3'
        self.zone.full_clean()
        self.zone.save()
        self.zone.refresh_from_db()
        self.assertEqual(self.zone.port_spec, '1,2,3')

    def test_stale_zone_on_add_then_reconfirm(self):
        url, data = self._open(self.server)
        self.assertEqual(data['target_zone'], self.zone.pk)
        self._narrow_access()
        self._reject(url, {**data, 'rack_policy': LOCAL}, 'rack_policy', STALE)
        self._opted_in()

    def test_stale_zone_on_edit_then_reconfirm(self):
        row = self._add(self.server, rack_policy='')
        url, data = self._open(self.server, row)
        self.assertEqual(str(data['target_zone']), str(self.zone.pk))
        self._narrow_access()
        self._reject(url, {**data, 'rack_policy': LOCAL, 'connection_name': 'new-label'},
                     'rack_policy', STALE)
        self._edit(row, LOCAL, connection_name='new-label')

    def test_cannot_transfer_add_confirmation_to_equivalent_plan(self):
        url, data = self._open(self.server)
        replacement = _management(self.other)
        for key in ('server_class', 'nic', 'target_zone'):
            self.assertNotEqual(data[key], replacement[key])
        self._reject(url, {**data, **replacement, 'rack_policy': LOCAL}, 'rack_policy', STALE)
        saved = self._add(self.other, rack_policy=LOCAL)
        self.assertEqual(getattr(saved, 'rack_policy', None), LOCAL)

    def test_correctly_scoped_equivalent_plan_accepts_management(self):
        saved = self._add(self.other, rack_policy=LOCAL)
        self.assertEqual(getattr(saved, 'rack_policy', None), LOCAL,
                         'BLOCKED second plan positive control needs persisted policy')

    def test_fresh_three_port_scope_accepts_management(self):
        self._narrow_access()
        self._opted_in()
        self._quantity(3)

    def test_wrong_class_nic_and_wrong_plan_zone_are_field_errors(self):
        alternate = _copy_to(self.server, server_class_id='alternate')
        foreign = _copy_to(self.server.nics.get(nic_id='mgmt'), server_class=alternate)
        for field, value in [('nic', foreign.pk), ('target_zone', _management(self.other)['target_zone'])]:
            with self.subTest(field=field):
                url, data = self._open(self.server)
                self._reject(url, {**data, field: value, 'rack_policy': LOCAL}, field, r'(?i)valid choice')
        self._add(self.server, rack_policy='')

    def test_model_legacy_cross_scope_controls(self):
        row = self._add(self.server)
        before = _stored()
        row.full_clean()
        for field, value in [('nic', self.other.nics.get(nic_id='mgmt')),
                             ('target_zone', self.other.plan.switch_classes.get(switch_class_id='l')
                              .port_zones.get(zone_type='oob'))]:
            with self.subTest(field=field):
                row.refresh_from_db()
                setattr(row, field, value)
                with self.assertRaises(ValidationError) as raised:
                    row.full_clean()
                self.assertEqual(set(raised.exception.message_dict), {field})
        self.assertEqual(_stored(), before)

    def test_wrong_class_edit_preserves_existing_nic_and_label(self):
        row = self._add(self.server)
        alternate = _copy_to(self.server, server_class_id='alternate')
        url, data = self._open(self.server, row)
        data.update(server_class=alternate.pk, connection_name='unconfirmed', rack_policy='')
        self._reject(url, data, 'nic', r'(?i)same server class')

    def test_model_checks_stored_rule_and_eligibility(self):
        fields = {field.name: field for field in PlanServerConnection._meta.concrete_fields}
        self.assertIn('rack_policy', fields.keys(), 'BLOCKED model contract requires a concrete field')
        field = fields['rack_policy']
        self.assertEqual((field.null, field.blank, field.get_default()), (False, True, ''))
        row = self._add(self.server)
        self.assertEqual(row.rack_policy, '')
        row.rack_policy = LOCAL
        row.full_clean()
        before = _stored()
        for target, value in [(row, 'unrecognized'), (self.server.connections.get(connection_id='frontend'), LOCAL)]:
            with self.subTest(connection=target.connection_id):
                target.rack_policy = value
                with self.assertRaises(ValidationError) as raised:
                    target.full_clean()
                self.assertEqual(set(raised.exception.message_dict), {'rack_policy'})
        self.assertEqual(_stored(), before)

    def test_permissioned_crud_and_legacy_edit(self):
        saved = self._add(self.server)
        listing = self.client.get(reverse(PREFIX + 'list'))
        self.assertContains(listing, saved.get_absolute_url())
        detail = self.client.get(saved.get_absolute_url())
        self.assertTemplateUsed(detail, 'netbox_hedgehog/planserverconnection.html')
        self.assertContains(detail, 'l/oob')
        url, data = self._open(self.server, saved)
        self.assertEqual(self.client.post(url, {**data, 'connection_name': 'retained-edit'}).status_code, 302)
        saved.refresh_from_db()
        self.assertEqual(saved.connection_name, 'retained-edit')
        before = _stored()
        delete = reverse(PREFIX + 'delete', args=[saved.pk])
        self.assertEqual(self.client.get(delete).status_code, 200)
        self.assertEqual(self.client.post(delete, {'confirm': True}).status_code, 302)
        self.assertEqual(_stored(), [entry for entry in before if entry['id'] != saved.pk])

    def test_denied_writes_leave_both_drafts_unchanged(self):
        saved = self._add(self.server)
        url, data = self._open(self.server, saved)
        self.client.force_login(get_user_model().objects.create_user(username='denied-827'))
        before = _stored(), _side_effects()
        for path, payload in [
            (self.add, {**_management(self.other), 'rack_policy': LOCAL}),
            (url, {**data, 'rack_policy': LOCAL}),
            (reverse(PREFIX + 'delete', args=[saved.pk]), {'confirm': True}),
        ]:
            with self.subTest(path=path):
                self.assertEqual(self.client.post(path, payload).status_code, 403)
                self.assertEqual((_stored(), _side_effects()), before)
