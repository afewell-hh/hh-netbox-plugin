"""Replacement evidence is local to a witnessed creation, never inferred from tags."""
import json
from collections import Counter
from dataclasses import dataclass

from django.core.serializers.json import DjangoJSONEncoder
from django.db.models.deletion import get_candidate_relations_to_delete
from django.db.models.fields.files import FieldFile

from dcim.models import Cable, CablePath, CableTermination, Device, Interface, InterfaceTemplate, Module, ModuleBay, Rack
from dcim.utils import object_to_path_node
from extras.models import TaggedItem

from netbox_hedgehog.models.topology_planning import PlanLocalityRange

from .device_generator import DeviceGenerator
from .rack_calculation import Refused
from .rack_preflight import _unsafe_cables


def refuse(reason):
    raise Refused(dict(code='rack_local_' + reason, error='Cannot safely replace rack inventory.'))


class _Encoder(DjangoJSONEncoder):
    def default(self, value):
        if isinstance(value, FieldFile):
            return value.name
        return super().default(value)


def frozen(rows):
    """Include PKs, nulls, complete nested JSON and field names in a detached value."""
    return json.dumps(rows, cls=_Encoder, sort_keys=True, separators=(',', ':'))


def locked(query):
    return list(query.order_by('pk').select_for_update(of=('self',)))


@dataclass(frozen=True)
class Footprint:
    racks: tuple
    devices: tuple
    cables: tuple
    locality: tuple
    records: tuple


def _ids(rows):
    return tuple(row.pk for row in rows)


def _check_dependents(rows):
    """Bound the actual reverse FK and generic relations, including SET_NULL,
    protected and through rows. Only the enumerated records may be affected.
    """
    allowed = {model: _ids(objects) for model, objects in rows.items()}
    for model, objects in rows.items():
        if not objects:
            continue
        for relation in get_candidate_relations_to_delete(model._meta):
            child = relation.related_model
            query = child._base_manager.filter(**{relation.field.name + '__in': objects})
            if query.exclude(pk__in=allowed.get(child, ())).exists():
                refuse('ownership')
        for field in model._meta.private_fields:
            if hasattr(field, 'bulk_related_objects'):
                query = field.bulk_related_objects(objects, 'default')
                if query.exclude(pk__in=allowed.get(query.model, ())).exists():
                    refuse('ownership')


def _check_new_children(plan, rows):
    """The two writers create only template ports and one root card per NIC.
    A manual extra child during creation must not enter the trusted baseline.
    """
    server = plan.server_classes.get()
    nics = dict(server.nics.values_list('nic_id', 'module_type_id'))
    hosts = {d.pk for d in rows[Device] if d.device_type_id == server.server_device_type_id}
    bays = {b.pk: b for b in rows[ModuleBay]}
    expected = Counter((pk, name) for pk in hosts for name in nics)
    if Counter((b.device_id, b.name) for b in bays.values()) != expected:
        refuse('ownership')
    if Counter(m.module_bay_id for m in rows[Module]) != Counter(bays.keys()):
        refuse('ownership')
    ports = Counter()
    for module in rows[Module]:
        bay = bays[module.module_bay_id]
        if (bay.device_id != module.device_id or bay.parent_id or bay.module_id
                or nics[bay.name] != module.module_type_id
                or module.custom_field_data.get('hedgehog_plan_id') != str(plan.pk)):
            refuse('ownership')
        for t in InterfaceTemplate.objects.filter(module_type_id=module.module_type_id):
            ports[module.device_id, module.pk, f'{bay.name}-{t.name}', t.type] += 1
    for device in rows[Device]:
        if device.pk not in hosts:
            for t in InterfaceTemplate.objects.filter(device_type_id=device.device_type_id):
                ports[device.pk, None, t.name, t.type] += 1
    if ports != Counter((p.device_id, p.module_id, p.name, p.type) for p in rows[Interface]):
        refuse('ownership')


def inventory_rows(plan, *, roots=None):
    """Read and check the bounded graph in the caller's transaction."""
    match = {'custom_field_data__hedgehog_plan_id': str(plan.pk)}
    rows = {model: locked(model.objects.filter(**match)) for model in (Rack, Device, Cable)}
    rows[PlanLocalityRange] = locked(PlanLocalityRange.objects.filter(plan=plan))
    if roots is not None:
        for model, objects in roots.items():
            if sorted(_ids(objects)) != list(_ids(rows[model])):
                refuse('ownership')
    devices = _ids(rows[Device])
    # A surviving card or port on a foreign device is evidence of a
    # partial footprint even when every plan-marked root is gone.
    for child in (Module, Interface):
        if child.objects.filter(**match).exclude(device_id__in=devices).exists():
            refuse('ownership')
    if not any(rows.values()):
        return None

    cables = _ids(rows[Cable])
    rows[ModuleBay] = locked(ModuleBay.objects.filter(device_id__in=devices))
    rows[Module] = locked(Module.objects.filter(device_id__in=devices))
    rows[Interface] = locked(Interface.objects.filter(device_id__in=devices))
    rows[CableTermination] = locked(CableTermination.objects.filter(cable_id__in=cables))
    # NetBox also retraces paths by array membership on cable deletion.
    # A foreign path containing one of these nodes is outside the boundary.
    nodes = {object_to_path_node(obj) for model in (Cable, Interface) for obj in rows[model]}
    paths = locked(CablePath.objects.filter(_nodes__overlap=sorted(nodes)))
    if ({p.pk for p in paths} != {p._path_id for p in rows[Interface] if p._path_id is not None}
            or any(not set(path._nodes) <= nodes for path in paths)):
        refuse('ownership')
    rows[CablePath] = paths
    if roots is not None:
        _check_new_children(plan, rows)
    if _unsafe_cables(set(devices), set(cables)):
        refuse('ownership')
    ports = {p.pk: p for p in rows[Interface]}
    for end in rows[CableTermination]:
        port = ports[end.termination_id]
        if (end.cable_end, end._device_id) != (port.cable_end, port.device_id):
            refuse('ownership')

    tags = []
    for model in (Rack, Device, Cable, Interface):
        expected = {obj.pk for obj in rows[model] if model is not Interface or obj.cable_id and not obj.module_id}
        assignments = locked(TaggedItem.objects.filter(
            content_type__app_label='dcim', content_type__model=model._meta.model_name,
            object_id__in=_ids(rows[model]), tag__slug=DeviceGenerator.DEFAULT_TAG_SLUG,
        ))
        if {a.object_id for a in assignments} != expected:
            refuse('ownership')
        tags.extend(assignments)
    rows[TaggedItem] = tags
    _check_dependents(rows)
    return rows


def capture(plan, *, roots=None):
    """Keep the existing transient proof distinct from versioned evidence."""
    rows = inventory_rows(plan, roots=roots)
    if rows is None:
        return None
    records = tuple((model._meta.label, frozen([
        {f.attname: getattr(obj, f.attname) for f in model._meta.concrete_fields} for obj in objects
    ])) for model, objects in rows.items())
    return Footprint(_ids(rows[Rack]), _ids(rows[Device]), _ids(rows[Cable]), _ids(rows[PlanLocalityRange]), records)
