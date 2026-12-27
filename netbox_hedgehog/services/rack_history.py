"""Protect active rack choices and saved evidence at destructive boundaries."""
from django.core.management.base import CommandError
from django.db.models import Q
from django.db.models.deletion import ProtectedError
from django.db.models.signals import pre_delete
from django.dispatch import receiver

from netbox_hedgehog.models.topology_planning import (
    GenerationState, PlanServerConnection, RackAcceptance, RackAttempt, RackOptOut, TopologyPlan,
)
from netbox_hedgehog.utils.snapshot_builder import has_rack_evidence

PROTECTED = (
    'Cannot remove or replace rack-local history. Review saved inventory first. '
    'For a draft without saved rack evidence, clear the policy in the connection editor.'
)


def has_private_history(ids, using=None):
    """Even an isolated or inconsistent reference is a hold until verified.

    Follow both sides of a misbound receipt. Never clear a plan merely because
    the suspect receipt's declared owner is somebody else.
    """
    evidence = (
        Q(pk__in=GenerationState.objects.filter(rack_generation_id__isnull=False).values('plan_id'))
        | Q(pk__in=RackAcceptance.objects.values('plan_id'))
        | Q(pk__in=RackAcceptance.objects.values('state__plan_id'))
        | Q(pk__in=RackAttempt.objects.values('plan_id'))
        | Q(pk__in=RackOptOut.objects.values('plan_id'))
    )
    return TopologyPlan.objects.using(using).filter(evidence, pk__in=ids).exists()


def protected_plans(ids, using=None):
    """Read live rows, including falsey markers and unrecognized nonblank policies."""
    if has_private_history(ids, using):
        return True
    if PlanServerConnection.objects.using(using).filter(server_class__plan_id__in=ids).exclude(
            rack_policy='').exists():
        return True
    snapshots = GenerationState.objects.using(using).filter(plan_id__in=ids).values_list('snapshot', flat=True)
    return any(has_rack_evidence(value) for value in snapshots.iterator(chunk_size=100))


def check_cleanup(plans):
    """Called in the command transaction before the first inventory or design write."""
    ids = list(plans.order_by('pk').select_for_update().values_list('pk', flat=True))
    if protected_plans(ids):
        raise CommandError(PROTECTED)
    return ids


def check_deletion(rows):
    if rows.model is PlanServerConnection:
        # Removing an already blank draft connection leaves any saved evidence intact.
        protected = rows.exclude(rack_policy='').exists()
    else:
        key = 'plan_id' if rows.model is GenerationState else 'pk'
        protected = protected_plans(rows.values_list(key, flat=True), rows.db)
    if protected:
        # NetBox displays the dependent objects, not the exception message.
        raise ProtectedError(PROTECTED, [PROTECTED])


@receiver(pre_delete, sender=GenerationState)
@receiver(pre_delete, sender=PlanServerConnection)
@receiver(pre_delete, sender=TopologyPlan)
def protect_cascades(sender, instance, using, **kwargs):
    """Collectors bypass model and queryset delete overrides on related rows."""
    check_deletion(sender.objects.using(using).filter(pk=instance.pk))
