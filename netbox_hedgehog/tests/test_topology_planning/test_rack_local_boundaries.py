"""#827 admission, event, preview and case boundaries. Decisions 8113374850 and 8113541472.

All opt-in tests use the real Add POST. A BLOCKED failure stops before the
local assertion. No implicit policy, reconstructed allocation or fake importer.
"""
import re
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml
from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.test import TestCase
from django.test.html import parse_html

from dcim.models import DeviceType, InterfaceTemplate, Manufacturer, ModuleType
from extras.events import serialize_for_event

from netbox_hedgehog.models.topology_planning import (
    BreakoutOption, DeviceTypeExtension, PlanServerConnection, PlanServerNIC, TopologyPlan,
)
from netbox_hedgehog.test_cases.exceptions import TestCaseValidationError
from netbox_hedgehog.test_cases.ingest import apply_case
from netbox_hedgehog.test_cases.runner import apply_case_id
from netbox_hedgehog.utils.topology_calculations import update_plan_calculations

from . import test_rack_local_lifecycle as lifecycle
from .rack_local_fixture import build_legacy_plan
from .test_rack_local_authoring import LOCAL, _second_draft
from .test_rack_local_lifecycle import _dispatch, _rows, _url
from .test_rack_local_safety import _stored


def _state():
    return {**_stored(), **_rows(Manufacturer, DeviceType, InterfaceTemplate, ModuleType,
                                 DeviceTypeExtension, BreakoutOption)}


@contextmanager
def _observe_writes():
    """Also observe ordinary DML that a later savepoint rollback could conceal."""
    writes = []

    def observe(execute, sql, params, many, context):
        if re.match(r'^\s*(INSERT|UPDATE|DELETE|TRUNCATE)\b', sql, re.I):
            writes.append(sql.split(' SET ')[0][:95])
        return execute(sql, params, many, context)

    with connection.execute_wrapper(observe):
        yield writes


def _document(version):
    """Same synthetic catalog and one real management connection, in each input dialect."""
    v2 = version == 2
    meta = dict(case_id='rack_827', name='Rack 827', version=version, managed_by='yaml')
    switch = dict(switch_class_id='l', hedgehog_role='server-leaf', fabric_name='management',
                  fabric_class='managed', topology_mode='spine-leaf')
    switch['device_type' if v2 else 'device_type_extension'] = 'access-827'
    spec = dict(
        plan=dict(name='import-827', status='draft'),
        switch_classes=[switch],
        switch_port_zones=[dict(switch_class='l', zone_type='oob', zone_name='oob', port_spec='1-4',
                                breakout_option='1x1g', allocation_strategy='sequential')],
        server_classes=[dict(server_class_id='h', server_device_type='host-827', quantity=7)],
        server_nics=[dict(server_class='h', nic_id='mgmt', module_type=(
            dict(manufacturer='synthetic-827', model='mgmt-827') if v2 else 'mgmt-827'))],
        server_connections=[dict(server_class='h', connection_id='management', nic='mgmt', port_index=0,
                                 ports_per_connection=1, hedgehog_conn_type='unbundled', distribution='same-switch',
                                 target_zone='l/oob', speed=1, port_type='ipmi')],
    )
    if v2:
        return dict(apiVersion='diet/v2', kind='TopologyPlan', metadata=meta, spec=spec)
    return dict(meta=meta, **spec, reference_data=dict(
        manufacturers=[dict(id='maker', name='Synthetic-827', slug='synthetic-827')],
        device_types=[dict(id=slug, manufacturer='maker', model=slug, slug=slug)
                      for slug in ('host-827', 'access-827')],
        device_type_extensions=[dict(id='access-827', device_type='access-827')],
        module_types=[dict(id='mgmt-827', manufacturer='maker', model='mgmt-827')],
        breakout_options=[dict(id='1x1g', breakout_id='1x1g')],
    ))


def _load(document):
    with TemporaryDirectory() as root:
        Path(root, 'rack_827.yaml').write_text(yaml.safe_dump(document))
        return apply_case_id('rack_827', root=root, reference_mode='require')


class RackCaseTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.existing = build_legacy_plan('R2')

    def _ordinary(self, version, *, defaults=False):
        document = _document(version)
        if defaults:
            spec = document['spec'] if version == 2 else document
            spec['server_connections'][0]['rack_policy'] = ''
            spec['server_classes'][0].update(place_in_racks=False, servers_per_rack=None, membership_only=False)
        with _observe_writes() as writes:
            plan = _load(document)
        self.assertTrue(any('INSERT' in sql and 'topologyplan' in sql for sql in writes))
        self.assertNotEqual(plan.pk, self.existing.pk)
        self.assertEqual(plan.name, 'import-827')
        host = plan.server_classes.get(server_class_id='h')
        self.assertEqual((host.quantity, host.place_in_racks, host.servers_per_rack, host.membership_only),
                         (7, False, None, False))
        self.assertEqual(host.nics.get(nic_id='mgmt').module_type.model, 'mgmt-827')
        zone = plan.switch_classes.get(switch_class_id='l').port_zones.get(zone_name='oob')
        self.assertEqual(zone.port_spec, '1-4')
        if version == 1:
            row = host.connections.get(connection_id='management')
            self.assertEqual((row.target_zone_id, getattr(row, 'rack_policy', '')), (zone.pk, ''))
        # v2 currently resolves the NIC and zone but has no connection upsert.
        # No claim of topology equivalence for an accepted v2 document.

    def test_ordinary_v1_document(self):
        self._ordinary(1)

    def test_ordinary_v2_document(self):
        self._ordinary(2)

    def test_v1_explicit_unrestricted_defaults(self):
        self._ordinary(1, defaults=True)

    def test_v2_explicit_unrestricted_defaults(self):
        self._ordinary(2, defaults=True)

    def _reject(self, version, key, value, *, direct=False, existing=False):
        document = _document(version)
        spec = document['spec'] if version == 2 else document
        if existing:
            plan = _load(_document(version))
            self.assertEqual(plan.server_classes.get().quantity, 7)
            spec['server_classes'][0]['quantity'] = 6
        section = 'server_connections' if key == 'rack_policy' else 'server_classes'
        spec[section][0][key] = value
        before = _state()
        failure = None
        with _observe_writes() as writes:
            try:
                if direct:
                    apply_case(document, reference_mode='require')
                else:
                    _load(document)
            except TestCaseValidationError as exc:
                failure = exc
        if failure is None:
            saved = TopologyPlan.objects.filter(name='import-827')
            hosts = [dict(id=h.pk, quantity=h.quantity, placement=h.place_in_racks, density=h.servers_per_rack,
                          membership=h.membership_only,
                          connections=[(r.connection_id, getattr(r, 'rack_policy', None))
                                       for r in h.connections.all()])
                     for plan in saved for h in plan.server_classes.all()]
            self.fail(f'accepted {section}.{key}={value!r}, hosts={hosts}, writes={len(writes)}')
        self.assertEqual(writes, [])
        self.assertEqual(_state(), before)
        self.assertEqual(len(failure.errors), 1)
        error, = failure.errors
        self.assertEqual(error['code'], 'rack_local_unsupported')
        prefix = 'spec.' if version == 2 else ''
        identity = 'management' if section == 'server_connections' else 'h'
        self.assertIn(error['path'], {f'{prefix}{section}[{index}].{key}' for index in (0, identity)})
        self.assertRegex(error['message'], r'(?i)unsupported|not supported|cannot|not allowed')

    def test_v1_policy(self):
        self._reject(1, 'rack_policy', LOCAL)

    def test_v2_policy(self):
        self._reject(2, 'rack_policy', LOCAL)

    def test_direct_v1_policy(self):
        self._reject(1, 'rack_policy', LOCAL, direct=True)

    def test_direct_v2_policy(self):
        self._reject(2, 'rack_policy', LOCAL, direct=True)

    def test_v1_policy_update(self):
        self._reject(1, 'rack_policy', LOCAL, existing=True)

    def test_v2_policy_update(self):
        self._reject(2, 'rack_policy', LOCAL, existing=True)

    def test_v1_unknown_policy(self):
        self._reject(1, 'rack_policy', 'unknown-827')

    def test_v2_unknown_policy(self):
        self._reject(2, 'rack_policy', 'unknown-827')

    def test_v1_false_is_not_blank_policy(self):
        self._reject(1, 'rack_policy', False)

    def test_v2_false_is_not_blank_policy(self):
        self._reject(2, 'rack_policy', False)

    def test_v1_null_is_not_blank_policy(self):
        self._reject(1, 'rack_policy', None)

    def test_v2_null_is_not_blank_policy(self):
        self._reject(2, 'rack_policy', None)

    def test_v1_zero_is_not_false_placement(self):
        self._reject(1, 'place_in_racks', 0)

    def test_v2_zero_is_not_false_placement(self):
        self._reject(2, 'place_in_racks', 0)

    def test_v1_rack_placement(self):
        self._reject(1, 'place_in_racks', True)

    def test_v2_rack_placement(self):
        self._reject(2, 'place_in_racks', True)

    def test_v1_density(self):
        self._reject(1, 'servers_per_rack', 3)

    def test_v2_density(self):
        self._reject(2, 'servers_per_rack', 3)

    def test_v1_membership(self):
        self._reject(1, 'membership_only', True)

    def test_v2_membership(self):
        self._reject(2, 'membership_only', True)


class ExistingLocalImportTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_user(
            username='import-827', is_staff=True, is_superuser=True,
        ))
        self.plan = lifecycle.RackLocalLifecycleTests._plan(self, 'R2', local=True)
        # Simulate case ownership only. The management choice must be real.
        self.plan.custom_field_data = {'managed_by': 'yaml', 'yaml_case_id': 'rack_827'}
        self.plan.save()
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.custom_field_data['yaml_case_id'], 'rack_827')
        self.assertEqual(self.plan.server_classes.get().connections.get(connection_id='management').rack_policy,
                         LOCAL)

    def _refuse_overwrite(self, version, *, explicit_blank):
        document = _document(version)
        spec = document['spec'] if version == 2 else document
        spec['plan']['name'] = self.plan.name
        spec['server_classes'][0]['quantity'] = 6
        if explicit_blank:
            spec['server_connections'][0]['rack_policy'] = ''
        before = _state()
        with _observe_writes() as writes, self.assertRaises(TestCaseValidationError) as refused:
            _load(document)
        self.assertEqual(writes, [])
        self.assertEqual(_state(), before)
        self.assertEqual([e['code'] for e in refused.exception.errors], ['rack_local_unsupported'])
        self.assertRegex(refused.exception.errors[0]['message'], r'(?i)rack.policy|rack.local|one-local')

    def test_v1_omission_cannot_bypass_opt_out(self):
        self._refuse_overwrite(1, explicit_blank=False)

    def test_v2_omission_cannot_bypass_opt_out(self):
        self._refuse_overwrite(2, explicit_blank=False)

    def test_v1_blank_cannot_bypass_opt_out(self):
        self._refuse_overwrite(1, explicit_blank=True)

    def test_v2_blank_cannot_bypass_opt_out(self):
        self._refuse_overwrite(2, explicit_blank=True)


def _visible(node):
    if isinstance(node, str):
        return True
    attrs = dict(node.attributes)
    return (node.name not in ('script', 'style', 'template', 'noscript') and 'hidden' not in attrs
            and 'd-none' not in (attrs.get('class') or '').split()
            and 'display:none' not in (attrs.get('style') or '').replace(' ', '').lower())


def _nodes(root, *names):
    if isinstance(root, str) or not _visible(root):
        return
    if root.name in names:
        yield root
    for child in root.children:
        yield from _nodes(child, *names)


def _text(node):
    if isinstance(node, str):
        return ' '.join(node.split())
    return ' '.join(filter(None, (_text(child) for child in node.children if _visible(child))))


def _cells(table):
    return [tuple(_text(cell) for cell in _nodes(row, 'td', 'th')) for row in _nodes(table, 'tr')]


def _generate_buttons(root, url):
    for form in _nodes(root, 'form'):
        attrs = dict(form.attributes)
        if (attrs.get('method') or '').lower() != 'post' or attrs.get('action') not in (None, '', url):
            continue
        for button in _nodes(form, 'button', 'input'):
            attrs = dict(button.attributes)
            if 'disabled' in attrs:
                continue
            default_type = 'submit' if button.name == 'button' else ''
            if attrs.get('type', default_type).lower() in ('submit', 'image'):
                yield _text(button) or attrs.get('value', '')


class RackPresentationTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_user(
            username='preview-827', is_staff=True, is_superuser=True,
        ))

    def _plan(self, case='R2', *, local):
        plan = lifecycle.RackLocalLifecycleTests._plan(self, case, local=local)
        _second_draft(plan)
        return plan

    def _read(self, url, template):
        before = _state()
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, template)
        self.assertEqual(_dispatch(callbacks), [])
        self.assertEqual(_state(), before)
        return parse_html(response.content.decode())

    def _preview(self, plan):
        page = self._read(_url(plan, 'generate'), 'netbox_hedgehog/topology_planning/topologyplan_generate.html')
        self.assertIn('Generation Preview', _text(page))
        return page

    def _detail(self, plan):
        row = plan.server_classes.get().connections.get(connection_id='management')
        page = self._read(row.get_absolute_url(), 'netbox_hedgehog/planserverconnection.html')
        rows = _cells(page)
        self.assertIn(('Target Zone', 'l/oob'), rows)
        self.assertIn(('Port Index', '0'), rows)
        self.assertEqual([value.split()[0] for key, value in rows if key == 'NIC'], ['mgmt'])
        return rows

    def _event(self, plan, name):
        row = plan.server_classes.get().connections.get(connection_id=name)
        before = _state()
        event = serialize_for_event(row)
        self.assertEqual(_state(), before)
        self.assertEqual((event['id'], event['server_class'], event['connection_id'], event['nic'],
                          event['port_index'], event['target_zone'], event['port_type']),
                         (row.pk, row.server_class_id, name, row.nic_id, 0, row.target_zone_id, row.port_type))
        self.assertIs(type(event['port_index']), int)
        zone = row.target_zone
        self.assertEqual((zone.switch_class.fabric_name, str(zone), row.nic.nic_id),
                         ('management', 'l/oob', 'mgmt') if name == 'management' else ('frontend', 'a/server', 'data'))
        return event

    def test_preview_observers_exclude_inert_markup_and_recognize_unlabelled_submit(self):
        page = parse_html("""
            <div hidden><table><tr><td>rack-00</td></tr></table></div>
            <table><tr><td>rack-01</td><td><strong>3</strong></td></tr></table>
            <form method="post"><button disabled>Generate</button><button>Proceed</button></form>
            <form method="post" action="/other/"><input type="submit"></form>
        """)
        self.assertEqual(_cells(page), [('rack-01', '3')])
        self.assertEqual(list(_generate_buttons(page, '/generate/')), ['Proceed'])
        self.assertEqual(list(_generate_buttons(page, '/other/')), ['Proceed', ''])

    def test_ordinary_event_endpoint_identities(self):
        plan = self._plan(local=False)
        for name in ('management', 'frontend'):
            self._event(plan, name)

    def test_ordinary_event_has_explicit_blank_policy(self):
        plan = self._plan(local=False)
        events = [self._event(plan, name) for name in ('management', 'frontend')]
        self.assertEqual([event.get('rack_policy') for event in events], ['', ''])

    def test_local_event_is_scoped_to_management(self):
        plan = self._plan(local=True)
        events = [self._event(plan, name) for name in ('management', 'frontend')]
        self.assertEqual([event.get('rack_policy') for event in events], [LOCAL, ''])

    def test_ordinary_detail_endpoints(self):
        self._detail(self._plan(local=False))

    def test_ordinary_detail_labels_existing_distribution(self):
        rows = self._detail(self._plan(local=False))
        self.assertIn(('Rack policy', 'Existing distribution'), rows)

    def test_local_detail_names_policy_and_fabric(self):
        rows = self._detail(self._plan(local=True))
        self.assertIn(('Rack policy', 'One switch in each occupied rack'), rows)
        self.assertIn(('Fabric', 'management'), rows)

    def test_ordinary_preview_before_generation(self):
        plan = self._plan(local=False)
        result = update_plan_calculations(plan)
        self.assertEqual(result['errors'], [])
        self.assertEqual(result['summary']['f'], {'calculated': 1, 'override': 2, 'effective': 2})
        page = self._preview(plan)
        self.assertIn('No previous generation detected', _text(page))
        self.assertIn('Generate Devices', list(_generate_buttons(page, _url(plan, 'generate'))))
        # This ordinary preview currently counts only the 14 server cables.
        # Pooled R2 also has six fabric links. No all-link accuracy claim here.
        for item in [('Devices', '14'), ('Servers', '7'), ('Switches', '7'), ('Cables', '14')]:
            self.assertIn(item, _cells(page))

    def test_local_preview_uses_rack_rows_and_displays_effective_counts(self):
        plan = self._plan(local=True)
        self.assertEqual(update_plan_calculations(plan)['errors'], [])
        page = self._preview(plan)
        self.assertIn('No previous generation detected', _text(page))
        self.assertIn('Generate Devices', list(_generate_buttons(page, _url(plan, 'generate'))))
        rows = _cells(page)
        for item in [('Devices', '15'), ('Servers', '7'), ('Switches', '8'), ('Cables', '22')]:
            self.assertEqual([r for r in rows if r and r[0] == item[0]], [item])
        tables = [_cells(t) for t in _nodes(page, 'table')]
        planned = ('Rack', 'Leaf', 'Position', 'Demand', 'Capacity', 'Free')
        self.assertEqual([t for t in tables if t and t[0] == planned], [[
            planned, ('rack-00', 'l-01', 'U1 front', '3', '4', '1'),
            ('rack-01', 'l-02', 'U1 front', '3', '4', '1'),
            ('rack-02', 'l-03', 'U1 front', '1', '4', '3'),
        ]])
        explanations = [_text(p) for p in _nodes(page, 'p') if 'management' in _text(p).lower()]
        self.assertTrue(any(
            re.search(r'(?i)pool\w*.{0,50}\b2\b', text)
            and re.search(r'(?i)one (?:switch|leaf) (?:in each|per) occupied rack', text)
            for text in explanations
        ), explanations)
        counts = ('Class', 'Calculated', 'Override', 'Effective')
        summary = [t for t in tables if t and t[0] == counts]
        self.assertEqual(len(summary), 1)
        self.assertCountEqual(summary[0][1:], [
            ('l', '3', '—', '3'), ('m', '2', '2', '2'), ('a', '1', '1', '1'), ('f', '1', '2', '2'),
        ])

    def test_n2_preview_cannot_offer_cross_rack_borrowing(self):
        plan = self._plan('N2', local=True)
        page = self._preview(plan)
        from netbox_hedgehog.services.rack_policy import PENDING

        # A NetBox success notification for Add also mentions management and l/oob.
        # Account for the two known notices explicitly. Any further alert is a
        # failure, even when a duplicate shortage uses different wording.
        alerts = [n for n in _nodes(page, 'div', 'p', 'li') if dict(n.attributes).get('role') == 'alert']
        created = 'Created Server Connection h/management → l/oob'
        success, = [n for n in alerts if _text(n) == created]
        self.assertTrue(any('text-bg-success' in dict(node.attributes).get('class', '').split()
                            for node in _nodes(success, 'div')))
        notices = [_text(n) for n in alerts]
        panel, = [node for node in _nodes(page, 'section') if dict(node.attributes).get('id') == 'rack-capacity']
        shortage = [_text(node) for node in _nodes(panel, 'div', 'p', 'li')
                    if dict(node.attributes).get('role') == 'alert'
                    and 'l/oob' in _text(node) and 'management' in _text(node)]
        self.assertEqual(len(shortage), 1, notices)
        self.assertCountEqual(notices, [created, PENDING, shortage[0]])
        self.assertRegex(shortage[0], r'(?i)rack-00.{0,45}\b3\b.{0,85}\b2\b.{0,20}available')
        self.assertNotIn('rack-01', shortage[0])
        for action in ('generate', 'generate_update'):
            self.assertEqual(list(_generate_buttons(page, _url(plan, action))), [])


# Target, single change, diagnostic family and the identifying operator detail.
# Explicit zone 5 (not the fallback uplink count) gives one link to two spines.
CHANGES = {
    'density': ('host', {'servers_per_rack': None}, 'missing_input', r'servers.per.rack|rack density'),
    'disabled': ('host', {'place_in_racks': False, 'servers_per_rack': None},
                 'missing_input', r'rack placement|place_in_racks'),
    'profile': ('profile', {'hedgehog_profile_name': ''}, 'missing_input', r'profile'),
    'height': ('type', {'u_height': 0}, 'missing_input', r'height'),
    'mclag': ('leaf', {'redundancy_type': 'mclag', 'redundancy_group': 'pair'}, 'unsupported', r'mclag'),
    'eslag': ('leaf', {'redundancy_type': 'eslag', 'redundancy_group': 'pair'}, 'unsupported', r'eslag'),
    'family': ('leaf', {'topology_mode': ''}, 'missing_input', r'topology|family'),
    'mesh': ('leaf', {'topology_mode': 'mesh'}, 'unsupported', r'mesh'),
    'unmanaged': ('leaf', {'fabric_class': 'unmanaged'}, 'unsupported', r'unmanaged'),
    'peer': ('uplink', {}, 'unsupported', r'peer'),
    'interleaved': ('access', {'allocation_strategy': 'interleaved'}, 'unsupported', r'interleaved|sequential'),
    'rail_zero': ('management', {'rail': 0}, 'unsupported', r'rail'),
    'bundled': ('management', {'hedgehog_conn_type': 'bundled'}, 'unsupported', r'bundled'),
    'alternating': ('management', {'distribution': 'alternating'}, 'unsupported', r'alternating|same.switch'),
    'overlap': ('uplink', {'port_spec': '2,6'}, 'port', r'\bE1/2\b'),
    'one_spine': ('spine', {'override_quantity': 1}, 'spine', r'spine'),
    'odd': ('uplink', {'port_spec': '5'}, 'spine', r'uplink'),
    'shared': ('extra', {}, 'conflict', r'extra'),
    'reuse': ('extra', {}, 'port', r'mgmt.*(?:p0|index 0)'),
}


class RackEligibilityTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_user(
            username='constraints-827', is_staff=True, is_superuser=True,
        ))

    def _draft(self, local):
        plan = lifecycle.RackLocalLifecycleTests._plan(self, 'R2', local=local)
        _second_draft(plan)
        host = plan.server_classes.get()
        spare = PlanServerNIC(server_class=host, nic_id='other', module_type=host.nics.get(nic_id='mgmt').module_type)
        spare.full_clean()
        spare.save()
        result = update_plan_calculations(plan)
        self.assertEqual(result['errors'], [])
        self.assertEqual(result['summary']['l']['effective'], 3 if local else 2)
        return plan

    def _change(self, plan, case):
        # Represent drift after a valid draft, even where normal editing would refuse it.
        host = plan.server_classes.get()
        leaf = plan.switch_classes.get(switch_class_id='l')
        spine = plan.switch_classes.get(switch_class_id='m')
        management = host.connections.get(connection_id='management')
        target, fields, *_ = CHANGES[case]
        if target == 'extra':
            # Paired controls. Both add the same competing connection. Only
            # the NIC differs. Reuse must identify the duplicate terminal.
            shared = case == 'shared'
            nic = host.nics.get(nic_id='other') if shared else management.nic
            zone = management.target_zone
            extra = PlanServerConnection.objects.create(
                server_class=host, connection_id='extra', nic=nic, port_index=0, ports_per_connection=1,
                target_zone=zone, speed=1, port_type='ipmi',
                hedgehog_conn_type='unbundled', distribution='same-switch',
            )
            extra.refresh_from_db()
            self.assertEqual((extra.nic_id, extra.port_index, extra.target_zone_id), (nic.pk, 0, zone.pk))
            self.assertEqual(extra.nic_id == management.nic_id, not shared)
            self.assertEqual(extra.target_zone_id, management.target_zone_id)
        else:
            obj = {
                'host': host, 'type': host.server_device_type, 'profile': leaf.device_type_extension,
                'leaf': leaf, 'spine': spine, 'management': management, 'access': management.target_zone,
                'uplink': leaf.port_zones.get(zone_type='uplink'),
            }[target]
            if case == 'peer':
                fields = {'peer_zone_id': spine.port_zones.get(zone_type='fabric').pk}
            qs = type(obj).objects.filter(pk=obj.pk)
            original = qs.values().get()
            for key, value in fields.items():
                self.assertNotEqual(original[key], value)
            self.assertEqual(qs.update(**fields), 1)
            self.assertEqual(qs.values().get(), {**original, **fields})
        plan.refresh_from_db()

    def test_isolated_changes_are_persisted_and_reversible(self):
        plan = self._draft(False)
        initial = _state()
        for case in CHANGES:
            with self.subTest(case=case):
                with transaction.atomic():
                    self._change(plan, case)
                    self.assertNotEqual(_state(), initial)
                    transaction.set_rollback(True)
                self.assertEqual(_state(), initial)

    def _refuse(self, case):
        plan = self._draft(True)
        self._change(plan, case)
        _, _, code, detail = CHANGES[case]
        before = _state()
        with _observe_writes() as writes:
            result = update_plan_calculations(plan)
        self.assertEqual(writes, [])
        self.assertEqual(_state(), before)
        self.assertEqual(result['summary'], {})
        self.assertTrue(result['errors'])
        causes = {e.get('code') for e in result['errors']}
        required = 'rack_local_' + code
        self.assertIn(required, causes)
        self.assertLessEqual(causes, {required, 'rack_local_conflict'} if case == 'reuse' else {required})
        for error in result['errors']:
            if error.get('code') != required:
                self.assertIn('extra', error['error'])
                continue
            message = error['error']
            self.assertRegex(message, '(?i)' + detail)
            if case in ('density', 'disabled', 'height'):
                self.assertRegex(message, r'\bh\b|host-827')
            else:
                self.assertRegex(message, r'\bmanagement\b|\bl/oob\b|\baccess-827\b')
            if case == 'overlap':
                self.assertRegex(message, r'(?i)overlap|reus|already|both zones|shared')
            if case == 'one_spine':
                self.assertRegex(message, r'(?i)\b1\b|one spine')
            if case == 'odd':
                self.assertRegex(message, r'(?i)split|even|equal|divis')

    def test_reject_absent_rack_density(self):
        self._refuse('density')

    def test_reject_disabled_rack_placement(self):
        self._refuse('disabled')

    def test_reject_absent_leaf_profile(self):
        self._refuse('profile')

    def test_reject_unknown_host_height(self):
        self._refuse('height')

    def test_reject_mclag_pair(self):
        self._refuse('mclag')

    def test_reject_eslag_group(self):
        self._refuse('eslag')

    def test_reject_absent_topology_family(self):
        self._refuse('family')

    def test_reject_mesh_leaf(self):
        self._refuse('mesh')

    def test_reject_unmanaged_leaf(self):
        self._refuse('unmanaged')

    def test_reject_explicit_peer_target(self):
        self._refuse('peer')

    def test_reject_interleaved_access(self):
        self._refuse('interleaved')

    def test_reject_rail_zero_is_explicit(self):
        self._refuse('rail_zero')

    def test_reject_bundled_ipmi(self):
        self._refuse('bundled')

    def test_reject_alternating_ipmi(self):
        self._refuse('alternating')

    def test_reject_physical_parent_in_two_zones(self):
        self._refuse('overlap')

    def test_reject_single_effective_spine(self):
        self._refuse('one_spine')

    def test_reject_one_uplink_for_two_spines(self):
        self._refuse('odd')

    def test_reject_second_consumer_on_dedicated_leaf(self):
        self._refuse('shared')

    def test_reject_reused_source_port_identified_even_with_competing_consumer(self):
        self._refuse('reuse')
