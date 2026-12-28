"""Read-only checks against the actual cleanup set. Never authorization to write."""
from collections import defaultdict
from dataclasses import dataclass

from django.db.models import Q
from django.db.models.functions import Lower

from dcim.models import Cable, CableTermination, Device, Interface, Rack, RackReservation, Site

from .device_generator import DeviceGenerator
from .rack_calculation import device_name_keys


@dataclass(frozen=True)
class Destination:
    site_id: int | None
    problem: str = ''


def _unsafe_cables(devices, cables):
    """Check both directions, including an unowned cable attached to an owned device."""
    interfaces = Interface.objects.filter(device_id__in=devices)
    attached = dict(interfaces.exclude(cable_id=None).values_list('pk', 'cable_id'))
    if set(attached.values()) != cables:
        return True
    # Also inspect actual terminations. Cached Interface.cable alone cannot
    # prove ownership, or that both ends are still inside the replacement set.
    own_end = Q(termination_type__app_label='dcim', termination_type__model='interface',
                termination_id__in=interfaces.values('pk'))
    ends = CableTermination.objects.filter(Q(cable_id__in=cables) | own_end | Q(_device_id__in=devices))
    sides = defaultdict(list)
    for cable, side, app, model, pk in ends.values_list(
        'cable_id', 'cable_end', 'termination_type__app_label', 'termination_type__model', 'termination_id',
    ):
        if (app, model) != ('dcim', 'interface') or cable not in cables or attached.pop(pk, None) != cable:
            return True
        sides[cable].append(side)
    return bool(attached) or any(sorted(sides[c]) != ['A', 'B'] for c in cables)


def inspect_destination(plan, resolution):
    """Inspect without creating the default site, tag, role, rack or state.

    All conflicts use generic messages. A generation permission does not
    grant the caller view permission for another plan's inventory.
    """
    if resolution.errors or not resolution.placements:
        raise ValueError('An admitted physical layout is required.')
    site_id = Site.objects.filter(slug=DeviceGenerator.DEFAULT_SITE_SLUG).values_list('pk', flat=True).first()
    owned = dict(tags__slug=DeviceGenerator.DEFAULT_TAG_SLUG, custom_field_data__hedgehog_plan_id=str(plan.pk))
    racks = Rack.objects.filter(**owned)
    devices = Device.objects.filter(**owned)
    cables = Cable.objects.filter(**owned)
    if racks.exclude(site_id=site_id).exists() or devices.exclude(site_id=site_id).exists():
        return Destination(site_id, 'The destination site differs from the existing plan inventory.')
    rack_ids = set(racks.values_list('pk', flat=True))
    device_ids = set(devices.values_list('pk', flat=True))
    # Include racks which disappear after shrinking or renaming the design.
    if Device.objects.filter(rack_id__in=rack_ids).exclude(pk__in=device_ids).exists():
        return Destination(site_id, 'A rack scheduled for replacement has a foreign occupant.')
    if devices.exclude(rack_id=None).exclude(rack_id__in=rack_ids).exists():
        return Destination(site_id, 'An existing plan device is mounted in a rack outside the replacement set.')
    if RackReservation.objects.filter(rack_id__in=rack_ids).exists():
        return Destination(site_id, 'A rack scheduled for replacement has a reservation.')
    cable_ids = set(cables.values_list('pk', flat=True))
    if _unsafe_cables(device_ids, cable_ids):
        return Destination(site_id, 'A cable crosses the replacement boundary or has inconsistent terminations.')
    # A removed rack or renamed device can escape a name-only collision
    # check. Never adopt an untagged object or silently leave it behind.
    for model, ids in ((Rack, rack_ids), (Device, device_ids), (Cable, cable_ids)):
        if model.objects.filter(custom_field_data__hedgehog_plan_id=str(plan.pk)).exclude(pk__in=ids).exists():
            return Destination(site_id, 'A plan inventory record lacks its ownership tag.')
    if site_id is not None:
        rack_names = [r.rack for r in resolution.racks]
        if Rack.objects.filter(site_id=site_id, name__in=rack_names).exclude(pk__in=rack_ids).exists():
            return Destination(site_id, 'A planned rack name is already in use at the destination site.')
        keys = device_name_keys([p.name for p in resolution.placements])
        candidates = Device.objects.filter(site_id=site_id).exclude(pk__in=device_ids)
        if candidates.alias(name_key=Lower('name')).filter(name_key__in=keys).exists():
            return Destination(site_id, 'A planned device name is already in use at the destination site.')
    elif Site.objects.filter(name=DeviceGenerator.DEFAULT_SITE_NAME).exists():
        return Destination(site_id, 'The default destination site name already belongs to a different site.')
    return Destination(site_id)
