"""Private, synchronous first-result comparison. No persistence or public callers.

The independent reference is mandatory. Never build it from the records being
checked. 'consistent' says only that these projections agree at observation.
It is neither a verified snapshot nor authority to reuse the inventory.
"""
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
import json
from uuid import UUID

from django.db import transaction
from django.utils.timezone import is_aware

from dcim.models import Cable, CablePath, CableTermination, Device, Interface, Module, ModuleBay, Rack, Site
from extras.models import TaggedItem

from netbox_hedgehog.models.topology_planning import (
    GenerationState, PlanLocalityRange, RackAcceptance, RackAttempt, RackOptOut, TopologyPlan,
)
from netbox_hedgehog.models.topology_planning.generation import _valid_server_class_index

from ._rack_footprint import inventory_rows, refuse
from .device_generator import DeviceGenerator
from .rack_calculation import Refused


# V1 covers every concrete field on this adapter version. A field appearing
# or disappearing requires review. Only PKs and fingerprints leave this module.
_FIELDS = {
    Rack: ('racks', (
        'id created last_updated custom_field_data description comments weight weight_unit _abs_weight'
        ' width u_height starting_unit desc_units outer_width outer_height outer_depth outer_unit'
        ' mounting_depth max_weight _abs_max_weight form_factor rack_type_id name facility_id site_id'
        ' location_id tenant_id status role_id serial asset_tag airflow'
    )),
    Device: ('devices', (
        'id created last_updated custom_field_data description comments local_context_data'
        ' config_template_id device_type_id role_id tenant_id platform_id name serial asset_tag site_id'
        ' location_id rack_id position face status airflow primary_ip4_id primary_ip6_id oob_ip_id'
        ' cluster_id virtual_chassis_id vc_position vc_priority latitude longitude console_port_count'
        ' console_server_port_count power_port_count power_outlet_count interface_count front_port_count'
        ' rear_port_count device_bay_count module_bay_count inventory_item_count'
    )),
    ModuleBay: ('bays', (
        'id created last_updated custom_field_data device_id name label description _site_id'
        ' _location_id _rack_id module_id parent_id position lft rght tree_id level'
    )),
    Module: ('modules', (
        'id created last_updated custom_field_data description comments local_context_data device_id'
        ' module_bay_id module_type_id status serial asset_tag'
    )),
    Interface: ('interfaces', (
        'id created last_updated custom_field_data device_id name label description _site_id'
        ' _location_id _rack_id module_id cable_id cable_end mark_connected _path_id enabled mtu mode'
        ' parent_id bridge_id untagged_vlan_id qinq_svlan_id vlan_translation_policy_id'
        ' primary_mac_address_id _name lag_id type mgmt_only speed duplex wwn rf_role rf_channel'
        ' rf_channel_frequency rf_channel_width tx_power poe_mode poe_type wireless_link_id vrf_id'
    )),
    Cable: ('cables', (
        'id created last_updated custom_field_data description comments type status tenant_id label'
        ' color length length_unit _abs_length'
    )),
    CableTermination: ('ends', (
        'id created last_updated cable_id cable_end termination_type_id termination_id _device_id'
        ' _rack_id _location_id _site_id'
    )),
    CablePath: ('paths', (
        'id path is_active is_complete is_split _nodes'
    )),
    PlanLocalityRange: ('locality', (
        'id plan_id server_class_id rack_id switch_id zone_id rack_index distribution alloc_seq_start'
        ' alloc_seq_end server_ordinal_start server_ordinal_end logical_name_first logical_name_last'
        ' logical_sequence physical_sequence physical_ports_distinct port_count spans_boundary'
    )),
    TaggedItem: ('tags', (
        'id content_type_id object_id tag_id'
    )),
}


def _scalar(value):
    # Preserve microseconds (DjangoJSONEncoder truncates to milliseconds).
    if isinstance(value, (datetime, Decimal)):
        return str(value)
    refuse('unsupported')


def _native_json(value, depth=0):
    """Bound untrusted references before encoding. Native V1 has no floats."""
    if depth > 24:
        return False
    if type(value) is dict:
        return all(type(k) is str and _native_json(v, depth + 1) for k, v in value.items())
    if type(value) is list:
        return all(_native_json(v, depth + 1) for v in value)
    if type(value) is int:
        return -(2**63) <= value < 2**63
    return value is None or type(value) in (bool, str)


def _encoded(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False, default=_scalar).encode()


def _digest(value):
    return sha256(_encoded(value)).hexdigest()


def _manifest(rows):
    if not rows or rows.keys() != _FIELDS.keys():
        refuse('ownership')
    result = {'version': 1}
    for model, (name, declaration) in _FIELDS.items():
        fields = declaration.split()
        if {f.attname for f in model._meta.concrete_fields} != set(fields):
            refuse('unsupported')
        result[name] = [
            {'id': obj.pk, 'digest': _digest({key: getattr(obj, key) for key in fields})}
            for obj in sorted(rows[model], key=lambda row: row.pk)
        ]
    return result


@transaction.atomic
def observe(plan_id):
    """Fingerprint the actual graph. Observing a graph does not establish origin."""
    return _manifest(inventory_rows(TopologyPlan.objects.get(pk=plan_id)))


def _native_ports(rows, names):
    """Native ports only. Bind each host interface to its own top-level NIC."""
    cards = {card.pk: card for card in rows[Module]}
    bays = {bay.pk: bay for bay in rows[ModuleBay]}
    used_cards, used_bays = set(), set()
    result = {}
    for port in rows[Interface]:
        if (not port.enabled or port.mark_connected or port.speed is not None or port.parent_id is not None
                or not isinstance(port.custom_field_data, dict)
                or port.custom_field_data.get('hedgehog_breakout_index') is not None):
            return None
        slot = module_type = None
        if port.module_id is not None:
            card = cards.get(port.module_id)
            if card is None or card.device_id != port.device_id:
                return None
            bay = bays.get(card.module_bay_id)
            if (bay is None or bay.device_id != port.device_id or bay.parent_id is not None
                    or bay.module_id is not None or card.status != 'active'):
                return None
            slot, module_type = bay.name, card.module_type_id
            used_cards.add(card.pk)
            used_bays.add(bay.pk)
        result[names[port.pk]] = [port.type, slot, module_type]
    if used_cards != cards.keys() or used_bays != bays.keys():
        return None
    return result


def _matches_layout(rows, layout, site_id):
    """Check physical identities against the separate design-side prediction."""
    if (type(layout) is not dict or layout.keys() != {'version', 'mounts', 'links', 'free', 'ports'}
            or type(layout['version']) is not int or layout['version'] != 1
            or any(type(layout[key]) is not list for key in ('mounts', 'links', 'free'))):
        return False
    racks = {r.pk: r.name for r in rows[Rack]}
    devices = {d.pk: d.name for d in rows[Device]}
    # Endpoint syntax is device/port. A slash belongs only to the port.
    if (any(not name or '/' in name for name in devices.values())
            or len(set(devices.values())) != len(devices) or len(set(racks.values())) != len(racks)
            or any(r.site_id != site_id for r in rows[Rack])
            or any(d.site_id != site_id or d.rack_id is not None and d.rack_id not in racks for d in rows[Device])):
        return False
    mounts = {}
    for device in rows[Device]:
        u = device.position
        if u is not None and u != int(u):
            return False
        mounts[device.name] = [device.name, racks.get(device.rack_id), int(u) if u is not None else None, device.face]
    if len(layout['mounts']) != len(devices) or {m[1] for m in mounts.values() if m[1]} != set(racks.values()):
        return False
    for row in layout['mounts']:
        if (type(row) is not list or len(row) != 4 or type(row[0]) is not str
                or _encoded(mounts.pop(row[0], None)) != _encoded(row)):
            return False

    # Cable termination consistency, including the cached side and device,
    # was checked bidirectionally by inventory_rows. Compare each endpoint
    # once. Semantic order belongs to the retained design, not PK order.
    ports = {p.pk: f'{devices[p.device_id]}/{p.name}' for p in rows[Interface]}
    if len(set(ports.values())) != len(ports):
        return False
    if type(layout['ports']) is not dict or _encoded(layout['ports']) != _encoded(_native_ports(rows, ports)):
        return False
    unused = {ports[p.pk] for p in rows[Interface] if p.cable_id is None}
    if (not all(type(name) is str for name in layout['free']) or len(unused) != len(layout['free'])
            or unused != set(layout['free'])):
        return False
    cables = {c.pk: {} for c in rows[Cable]}
    for end in rows[CableTermination]:
        cables[end.cable_id][end.cable_end] = ports[end.termination_id]
    peers = {}
    for ends in cables.values():
        if ends.keys() != {'A', 'B'}:
            return False
        a, b = ends['A'], ends['B']
        peers[a], peers[b] = b, a
    for pair in layout['links']:
        if type(pair) is not list or len(pair) != 2 or not all(type(p) is str for p in pair):
            return False
        a, b = pair
        if peers.pop(a, None) != b or peers.pop(b, None) != a:
            return False
    return not peers


def _first_result(*, plan_id, site_id, actor_id, mode, state_id, accepted_at, generation_id,
                  attempt_id, request_id):
    """Shared joins for a synchronous first result. Caller must check opt-out history."""
    if (any(type(pk) is not int or not 0 < pk < 2**63 for pk in (plan_id, site_id, actor_id, state_id))
            or any(type(pk) is not UUID for pk in (generation_id, attempt_id, request_id))
            or type(accepted_at) is not datetime or not is_aware(accepted_at)
            or mode not in ('local', 'pooled')):
        return None
    plan = TopologyPlan.objects.select_for_update().get(pk=plan_id)
    receipt = RackAcceptance.objects.select_for_update().get(plan=plan)
    state = GenerationState.objects.select_for_update().get(plan=plan)
    # A second attempt, even failed, requires a separate history protocol.
    attempts = list(RackAttempt.objects.select_for_update().filter(plan=plan).order_by('pk')[:2])
    if len(attempts) != 1:
        return None
    owner = attempts[0]
    slug = DeviceGenerator.DEFAULT_SITE_SLUG
    if not (
        receipt.version == owner.version == 1
        and receipt.pk == state.rack_generation_id == generation_id
        and receipt.state_id == state.pk == state_id
        and receipt.attempt_id == owner.pk == attempt_id
        and owner.request_id == request_id and owner.actor_id == actor_id
        and receipt.mode == owner.mode == mode
        and owner.status == 'succeeded' and not owner.cause_code
        and owner.finished_at is not None and owner.admitted_at <= accepted_at <= owner.finished_at
        and receipt.accepted_at == state.generated_at == accepted_at
        and owner.base_generation_id is None and owner.opt_out_id is None
        and owner.job_pk is None and owner.queue_id is None
        and state.status == 'generated' and state.job_id is None and state.mismatch_report is None
        and receipt.site_id == site_id and receipt.site_slug == slug
        and _native_json(owner.destination) and _native_json(owner.ownership)
        and _encoded(owner.destination) == _encoded({'id': site_id, 'slug': slug})
        and _encoded(owner.ownership) == _encoded({'empty': True})
        and Site.objects.filter(pk=site_id, slug=slug).exists()
    ):
        return None
    return plan, receipt, state, owner


def _consistent(*, layout, inventory_digest, snapshot_digest, **reference):
    if not _native_json(layout):
        return False
    bound = _first_result(**reference)
    if not bound:
        return False
    plan, receipt, state, owner = bound
    if RackOptOut.objects.filter(plan=plan).exists():
        return False
    mode, site_id = receipt.mode, receipt.site_id
    snapshot = state.snapshot
    sections = {'server_classes', 'switch_classes', 'connections', 'port_zones', 'mclag_domains'}
    if mode == 'local':
        sections.add('rack_local_v1')
    if (not isinstance(snapshot, dict) or snapshot.keys() != sections or not _valid_server_class_index(snapshot)
            or not snapshot['connections'] or not snapshot['switch_classes'] or not snapshot['port_zones']
            or (mode == 'local' and _encoded(snapshot['rack_local_v1']) != _encoded(layout))
            or _encoded(owner.design) != _encoded(layout)
            or receipt.snapshot_digest != snapshot_digest or _digest(snapshot) != snapshot_digest):
        return False

    rows = inventory_rows(plan)
    actual = _manifest(rows)
    # Exact JSON comparison against the typed projection rejects extra fields,
    # reordered/duplicate rows and JSON true masquerading as integer 1.
    if _encoded(receipt.manifest) != _encoded(actual) or _digest(actual) != inventory_digest:
        return False
    used = sum(p.cable_id is not None and p.module_id is None for p in rows[Interface])
    return (receipt.device_count == state.device_count == len(rows[Device])
            and receipt.interface_count == state.interface_count == used
            and receipt.cable_count == state.cable_count == len(rows[Cable])
            and _matches_layout(rows, layout, site_id))


def compare(**reference):
    """Return a private comparison only. Unexpected DB faults propagate."""
    try:
        with transaction.atomic():
            if _consistent(**reference):
                return 'consistent'
    except (TopologyPlan.DoesNotExist, RackAcceptance.DoesNotExist, GenerationState.DoesNotExist, Refused):
        return 'unverified'
    return 'unverified'
