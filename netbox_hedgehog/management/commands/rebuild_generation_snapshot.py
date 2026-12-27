"""Management command: rebuild_generation_snapshot

Rebuilds GenerationState.snapshot for one or all plans.
Used after migration 0032 resets snapshots for plans with connections.
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from netbox_hedgehog.models.topology_planning import (
    GenerationState, PlanServerClass, PlanServerConnection, TopologyPlan,
)
from netbox_hedgehog.utils.snapshot_builder import build_plan_snapshot


def has_rack_evidence(snapshot):
    # The value may be empty or invalid. Its presence still matters after
    # opt-out or deletion of the connection that produced it.
    return isinstance(snapshot, dict) and ('rack_policy_drafts' in snapshot or 'rack_local_v1' in snapshot)


def _refuse(plan_id):
    raise CommandError(f'Cannot rebuild the rack-local snapshot for plan {plan_id} from design inputs.')


@transaction.atomic
def _rebuild(plan_id, only_empty):
    selection = GenerationState.objects.all()
    if plan_id is not None:
        if plan_id <= 0:
            raise CommandError('--plan requires a positive plan ID.')
        # Determine existence and eligibility from the same row. A missing
        # state is an error, but a nonempty one can be filtered out normally.
        row = selection.filter(plan_id=plan_id).values('pk', 'snapshot').first()
        if row is None:
            raise CommandError(f'No GenerationState found for plan_id={plan_id}')
        if only_empty and row['snapshot'] != {}:
            return []
        selected = {plan_id: row['pk']}
    else:
        if only_empty:
            selection = selection.filter(snapshot={})
        selected = dict(selection.order_by('plan_id').values_list('plan_id', 'pk'))

    # Freeze both identities: generation can replace a state for the same
    # plan. Never widen the batch or adopt a replacement while waiting.
    plans = {p.pk: p for p in TopologyPlan.objects.select_for_update().filter(pk__in=selected).order_by('pk')}
    states = list(GenerationState.objects.select_for_update().filter(pk__in=selected.values()).order_by('pk'))
    if (plans.keys() != selected.keys() or {s.plan_id: s.pk for s in states} != selected
            or (only_empty and any(s.snapshot != {} for s in states))):
        raise CommandError('Snapshot selection changed. Review the selected plans and retry.')

    # A plan lock alone does not prevent editing the policy on a connection.
    # Include currently blank connections, and check the entire batch before
    # building even the first candidate.
    servers = dict(
        PlanServerClass.objects.select_for_update().filter(plan_id__in=plans)
        .order_by('pk').values_list('pk', 'plan_id')
    )
    connections = (
        PlanServerConnection.objects.select_for_update().filter(server_class_id__in=servers)
        .order_by('pk').values_list('server_class_id', 'rack_policy')
    )
    for server_id, policy in connections:
        if policy:
            _refuse(servers[server_id])
    for state in states:
        if has_rack_evidence(state.snapshot):
            _refuse(state.plan_id)

    for state in states:
        state.snapshot = build_plan_snapshot(plans[state.plan_id])
        if has_rack_evidence(state.snapshot):
            _refuse(state.plan_id)
    for state in states:
        state.save(update_fields=['snapshot'])
    return [plans[state.plan_id].name for state in states]


class Command(BaseCommand):
    help = "Copy current design inputs into snapshots. This can mark a plan in sync without checking physical wiring."

    def add_arguments(self, parser):
        parser.add_argument(
            '--plan',
            type=int,
            dest='plan_id',
            help='Rebuild snapshot for a single plan ID only',
        )
        parser.add_argument(
            '--only-empty',
            action='store_true',
            default=False,
            help='Only rebuild plans whose snapshot is currently empty ({})',
        )

    def handle(self, *args, **options):
        names = _rebuild(options['plan_id'], options['only_empty'])
        for name in names:
            self.stdout.write(f"  Rebuilt snapshot for plan: {name}")
        self.stdout.write(self.style.SUCCESS(f"Rebuilt {len(names)} snapshot(s)."))
