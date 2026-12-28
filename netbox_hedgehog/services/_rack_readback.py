"""Private observation of one native, synchronous first result from empty.

The trusted witness must be kept separately by the rollback experiment. Its
snapshot digest covers the entire pre-write local projection. Never mint it
from the rows being checked. No proof of origin, authorization, concurrency
fence, or public status. Neither a blank nor a decision permits replacement.
"""
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from dcim.models import Device, DeviceRole, Rack
from django.db import transaction

from netbox_hedgehog.models.topology_planning import (
    GenerationState, PlanServerConnection, RackAcceptance, RackOptOut, TopologyPlan,
)
from netbox_hedgehog.models.topology_planning.generation import _valid_server_class_index

from . import _rack_design
from ._rack_footprint import inventory_rows
from ._rack_manifest import _digest, _encoded, _first_result, _manifest, _matches_layout, _native_json
from .rack_calculation import Refused


@dataclass(frozen=True)
class Witness:
    plan_id: int
    site_id: int
    actor_id: int
    state_id: int
    accepted_at: datetime
    generation_id: UUID
    attempt_id: UUID
    request_id: UUID
    snapshot_digest: str
    inventory_digest: str


def _indexed(rows, key):
    if type(rows) is not list or not rows:
        raise ValueError
    result = {}
    for row in rows:
        if type(row) is not dict:
            raise ValueError
        value = row[key]
        if key == 'id':
            if type(value) is not int or value <= 0:
                raise ValueError
        elif type(value) is not str or not value:
            raise ValueError
        if value in result:
            raise ValueError
        result[value] = row
    return result


def _usable(local):
    """Validate what this reader consumes, even for an unusable witness.

    A digest retained from a supported projection is still required. These
    checks do not reconstruct or certify arbitrary historical designs.
    """
    try:
        inputs, layout = local['inputs'], local['layout']
        if (type(inputs['plan_id']) is not int or inputs['plan_id'] != local['plan_id']
                or inputs['rack_height'] != 42 or type(layout['version']) is not int or layout['version'] != 1
                or layout.keys() != {'version', 'mounts', 'links', 'free', 'ports'}):
            return False
        servers = _indexed(inputs['servers'], 'server_class_id')
        if len(servers) != 1:
            return False
        profiles = _indexed(inputs['profiles'], 'id')
        models = {}
        for key, switch in _indexed(inputs['switches'], 'switch_class_id').items():
            profile = switch['device_type_extension_id']
            if type(profile) is not int:
                return False
            models[key] = profiles[profile]['device_type_id']
        connections = _indexed(inputs['connections'], 'id')
        if (any(c['rack_policy'] not in ('', 'one-local') for c in connections.values())
                or sum(c['rack_policy'] == 'one-local' for c in connections.values()) != 1):
            return False
        placements = _indexed(local['placements'], 'name')
        mounts = []
        for name, p in placements.items():
            key = p['class_id']
            model = servers[key]['server_device_type_id'] if p['category'] == 'server' else models[key]
            if type(model) is not int or model <= 0:
                return False
            if p['category'] not in ('server', 'leaf', 'spine'):
                return False
            mounts.append([name, p['rack'], p['position'], p['face']])
        if _encoded(mounts) != _encoded(layout['mounts']):
            return False
        ports = layout['ports']
        if type(ports) is not dict or any(type(p) is not list or len(p) != 3 for p in ports.values()):
            return False
        available = set(ports)
        links = []
        if type(local['links']) is not list:
            return False
        for source, target in local['links']:
            pair = [end['name'] + '/' + end['interface'] for end in (source, target)]
            for key in pair:
                available.remove(key)
            links.append(pair)
        return bool(links) and links == layout['links'] and sorted(available) == layout['free']
    except (KeyError, TypeError, ValueError):
        return False


def _saved_design(ref, receipt, state, owner):
    """Require exact witnessed bytes, including ordinary sections and order."""
    snapshot = state.snapshot
    if (type(snapshot) is not dict or not _native_json(snapshot)
            or receipt.snapshot_digest != ref.snapshot_digest or _digest(snapshot) != ref.snapshot_digest
            or not _native_json(owner.design) or _encoded(owner.design) != _encoded(snapshot)
            or not _valid_server_class_index(snapshot) or 'rack_policy_drafts' in snapshot
            or not _native_json(receipt.manifest) or _digest(receipt.manifest) != ref.inventory_digest):
        return None
    local = snapshot.get('rack_local_v1')
    if (type(local) is not dict or type(local.get('version')) is not int or local['version'] != 1
            or type(local.get('plan_id')) is not int or local['plan_id'] != ref.plan_id
            or type(local.get('inputs')) is not dict or type(local.get('layout')) is not dict):
        return None
    return local if _usable(local) else None


def _decision(plan, receipt, owner, local):
    """None for no decision, True for a bound blank, False for an unresolved history."""
    choices = list(RackOptOut.objects.select_for_update().filter(plan=plan).order_by('pk')[:2])
    if not choices:
        return None
    if len(choices) != 1:
        return False
    choice = choices[0]
    if (choice.version != 1 or choice.generation_id != receipt.pk or choice.invalidated_at is not None
            or choice.decided_at < owner.finished_at):
        return False
    original = [c['id'] for c in local['inputs']['connections'] if c['rack_policy'] == 'one-local']
    return original == [choice.connection_id] and PlanServerConnection.objects.filter(
        pk=choice.connection_id, server_class__plan=plan, rack_policy='',
    ).exists()


def _counts(layout):
    free = set(layout['free'])
    used = sum(port[1] is None and key not in free for key, port in layout['ports'].items())
    return len(layout['mounts']), used, len(layout['links'])


def _inventory_matches(plan, receipt, local):
    rows = inventory_rows(plan)
    if rows is None or _encoded(_manifest(rows)) != _encoded(receipt.manifest):
        return False
    # Role slugs can move without changing the FK on a single device.
    roles = dict(DeviceRole.objects.filter(pk__in={d.role_id for d in rows[Device]}).values_list('pk', 'slug'))
    placements = {p['name']: p for p in local['placements']}
    if len(placements) != len(rows[Device]):
        return False
    inputs = local['inputs']
    profiles = {p['id']: p['device_type_id'] for p in inputs['profiles']}
    switch_types = {s['switch_class_id']: profiles[s['device_type_extension_id']] for s in inputs['switches']}
    for device in rows[Device]:
        expected = placements.get(device.name)
        if not expected or roles.get(device.role_id) != expected['category']:
            return False
        key = expected['class_id']
        model = (inputs['servers'][0]['server_device_type_id'] if expected['category'] == 'server'
                 else switch_types[key])
        if (device.device_type_id != model or device.status != 'planned'
                or device.custom_field_data.get('hedgehog_class') != key):
            return False
    return (all(r.u_height == inputs['rack_height'] and r.starting_unit == 1 and r.status == 'planned'
                for r in rows[Rack]) and _matches_layout(rows, local['layout'], receipt.site_id))


@transaction.atomic
def readback(ref):
    """Check identity before inventory, then compare the live draft last.

    A refused footprint cannot be observed completely and stays unknown.
    Only a completed comparison can establish inventory drift.
    """
    if (type(ref) is not Witness or type(ref.snapshot_digest) is not str or type(ref.inventory_digest) is not str):
        return 'unknown'
    try:
        bound = _first_result(
            plan_id=ref.plan_id, site_id=ref.site_id, actor_id=ref.actor_id, mode='local',
            state_id=ref.state_id, accepted_at=ref.accepted_at, generation_id=ref.generation_id,
            attempt_id=ref.attempt_id, request_id=ref.request_id,
        )
        if not bound:
            return 'unknown'
        plan, receipt, state, owner = bound
        local = _saved_design(ref, receipt, state, owner)
        if not local:
            return 'unknown'
        decision = _decision(plan, receipt, owner, local)
        if decision is False:
            return 'unknown'
        counts = _counts(local['layout'])
        if any((row.device_count, row.interface_count, row.cable_count) != counts for row in (receipt, state)):
            return 'unknown'
        if not _inventory_matches(plan, receipt, local):
            return 'inventory_changed'
        if decision or not _rack_design.matches(plan.pk, state.snapshot):
            return 'design_changed'
        return 'consistent'
    except (TopologyPlan.DoesNotExist, GenerationState.DoesNotExist, RackAcceptance.DoesNotExist, Refused):
        return 'unknown'
