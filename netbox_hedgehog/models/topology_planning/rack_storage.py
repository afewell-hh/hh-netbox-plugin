"""Private DIET generation evidence. No enrollment or transition API.

References to deletable inputs (Job, actor, connection and site) are captured
identities. Neither losing an input nor a later reuse of its label transfers an
attempt. The schema enforces row shape and exclusivity, not physical ownership.
"""
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q
from django.db.models.lookups import Exact
from django.db.models.signals import pre_delete
from django.dispatch import receiver


def _object(field):
    """Require a nonempty JSON object, including when JSON null is supplied."""
    kind = models.Func(F(field), function='jsonb_typeof', output_field=models.CharField())
    return Q(Exact(kind, models.Value('object'))) & ~Q(**{field: {}})


class _EvidenceRows(models.QuerySet):
    def update(self, **kwargs):
        raise ValidationError('Changing rack-local history requires an authorized transition.')

    def bulk_create(self, objs, **kwargs):
        if kwargs.get('update_conflicts'):
            raise ValidationError('Replacing rack-local history is unavailable.')
        return super().bulk_create(objs, **kwargs)


class _Evidence(models.Model):
    plan = models.ForeignKey('netbox_hedgehog.TopologyPlan', on_delete=models.PROTECT, related_name='+')
    version = models.PositiveSmallIntegerField(default=1)
    objects = _EvidenceRows.as_manager()

    class Meta:
        abstract = True
        default_permissions = ()

    def save(self, *args, **kwargs):
        if not self._state.adding or kwargs.get('force_update') or kwargs.get('update_fields'):
            raise ValidationError('Changing rack-local history requires an authorized transition.')
        # Never fall through from INSERT to UPDATE for an assigned identifier.
        kwargs['force_insert'] = True
        super().save(*args, **kwargs)


class RackOptOut(_Evidence):
    """A decision about one connection on one prior generation, never inferred."""
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    actor_id = models.PositiveBigIntegerField()
    generation_id = models.UUIDField()
    connection_id = models.PositiveBigIntegerField()
    decided_at = models.DateTimeField(auto_now_add=True)
    invalidated_at = models.DateTimeField(null=True)

    class Meta(_Evidence.Meta):
        constraints = [
            models.UniqueConstraint(fields=['plan'], condition=Q(invalidated_at=None), name='rack_single_decision'),
            models.CheckConstraint(name='rack_decision_shape', condition=(
                Q(version=1, actor_id__gt=0, connection_id__gt=0)
                & (Q(invalidated_at=None) | Q(invalidated_at__gte=F('decided_at')))
            )),
        ]


_ACTIVE = ('queued', 'running', 'uncertain')
_TERMINAL = ('succeeded', 'failed', 'retired')
_MODES = ('local', 'pooled')


class RackAttempt(_Evidence):
    """Keep terminal request and delivery identities after the NetBox Job expires."""
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    request_id = models.UUIDField()
    actor_id = models.PositiveBigIntegerField()
    base_generation_id = models.UUIDField(null=True)
    mode = models.CharField(max_length=8)
    opt_out = models.ForeignKey(RackOptOut, null=True, on_delete=models.PROTECT, related_name='+')
    design = models.JSONField()
    destination = models.JSONField()
    ownership = models.JSONField()
    job_pk = models.PositiveBigIntegerField(null=True)
    queue_id = models.UUIDField(null=True)
    status = models.CharField(max_length=12)
    admitted_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True)
    cause_code = models.CharField(max_length=48, blank=True)

    @classmethod
    def active_for(cls, plan):
        return cls.objects.filter(plan_id=plan.pk, status__in=_ACTIVE).exists()

    class Meta(_Evidence.Meta):
        constraints = [
            models.UniqueConstraint(fields=['plan'], condition=Q(status__in=_ACTIVE), name='rack_single_owner'),
            models.UniqueConstraint(fields=['plan', 'request_id'], name='rack_request_once'),
            models.UniqueConstraint(fields=['job_pk'], name='rack_job_once'),
            models.UniqueConstraint(fields=['queue_id'], name='rack_queue_once'),
            models.CheckConstraint(name='rack_delivery_pair', condition=(
                (Q(job_pk=None, queue_id=None) & ~Q(status__in=('queued', 'uncertain')))
                | Q(job_pk__isnull=False, job_pk__gt=0, queue_id__isnull=False)
            )),
            models.CheckConstraint(name='rack_opt_out_mode', condition=(
                Q(opt_out=None) | Q(mode='pooled', base_generation_id__isnull=False)
            )),
            models.CheckConstraint(name='rack_attempt_shape', condition=(
                Q(version=1, actor_id__gt=0, mode__in=_MODES, cause_code__regex=r'^[a-z0-9_]*$')
                & _object('design') & _object('destination') & _object('ownership')
                & (Q(status__in=_ACTIVE, finished_at=None) | Q(status__in=_TERMINAL, finished_at__isnull=False))
            )),
        ]


class RackAcceptance(_Evidence):
    """One current success per enrolled plan. Never infer a receipt from inventory."""
    generation_id = models.UUIDField(primary_key=True, editable=False)
    attempt = models.OneToOneField(RackAttempt, on_delete=models.PROTECT, related_name='+')
    state = models.OneToOneField('netbox_hedgehog.GenerationState', on_delete=models.PROTECT, related_name='+')
    accepted_at = models.DateTimeField()
    mode = models.CharField(max_length=8)
    site_id = models.PositiveBigIntegerField()
    site_slug = models.CharField(max_length=100)
    device_count = models.PositiveIntegerField()
    interface_count = models.PositiveIntegerField()
    cable_count = models.PositiveIntegerField()
    snapshot_digest = models.CharField(max_length=64)
    manifest = models.JSONField()

    class Meta(_Evidence.Meta):
        constraints = [
            models.UniqueConstraint(fields=['plan'], name='rack_current_receipt'),
            models.CheckConstraint(name='rack_receipt_shape', condition=(
                Q(version=1, mode__in=_MODES, site_id__gt=0, state_id__gt=0, device_count__gt=0,
                  interface_count__gt=0, cable_count__gt=0, snapshot_digest__regex=r'^[a-f0-9]{64}$')
                & ~Q(site_slug='') & _object('manifest')
                & Q(manifest__has_keys=['version', 'devices'], manifest__version=1,
                    manifest__devices__0__isnull=False)
                & Q(Exact(models.Func(F('manifest__devices'), function='jsonb_typeof',
                                      output_field=models.CharField()), models.Value('array')))
            )),
        ]


@receiver(pre_delete, sender=RackAttempt)
@receiver(pre_delete, sender=RackAcceptance)
@receiver(pre_delete, sender=RackOptOut)
def _retain_history(**kwargs):
    message = 'Cannot remove protected rack-local history.'
    raise models.ProtectedError(message, [message])
