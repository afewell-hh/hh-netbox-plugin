"""Explicit rack intent. Never send an opted-in draft to the pooled allocator."""
from django.core.exceptions import ValidationError

from netbox_hedgehog.choices import FabricClassChoices, HedgehogRoleChoices, PortZoneTypeChoices, TopologyModeChoices
from netbox_hedgehog.models.topology_planning import GenerationState, PlanServerConnection, PlanSwitchClass
from netbox_hedgehog.services.rack_history import has_private_history
from netbox_hedgehog.utils.snapshot_builder import has_rack_evidence

PENDING = (
    'This draft requires one management switch per occupied rack. '
    'Calculate or preview the design. Rack-local generation and exports are unavailable.'
)

UNVERIFIED = (
    'Stored rack-local evidence cannot be verified. Generation and downloads are blocked. '
    'Review the previous inventory before replacing it.'
)


def local_connections(plan):
    return PlanServerConnection.objects.filter(server_class__plan=plan).exclude(rack_policy='')


def has_saved_rack_evidence(plan):
    # Do not trust a reverse relation cached before an edit or job dispatch.
    if has_private_history([plan.pk]):
        return True
    snapshot = GenerationState.objects.filter(plan_id=plan.pk).values_list('snapshot', flat=True).first()
    return has_rack_evidence(snapshot)


def pooled_blocker(plan):
    """Only an unmarked result and no current rack policy permit pooled operations."""
    if has_saved_rack_evidence(plan):
        return UNVERIFIED
    if local_connections(plan).exists():
        return PENDING
    return None


def require_pooled_plan(plan):
    reason = pooled_blocker(plan)
    if reason:
        raise ValidationError(reason, code='rack_local_unsupported')


def require_pooled_generation(plan, *, allow_uncalculated=False):
    """Check management quantities without saving anything or changing export eligibility.

    Clearing a connection's policy leaves the saved local leaf and spine counts
    in place. The policy can even have been cleared on a different connection
    target, so start from the plan's OOB zones, not the current IPMI rows.
    Only construction may return False for an uncalculated plan. In that
    case the caller must defer site and tag creation until generation.
    """
    from netbox_hedgehog.utils.topology_calculations import calculate_spine_quantity, calculate_switch_quantity

    require_pooled_plan(plan)
    switches = PlanSwitchClass.objects.filter(plan_id=plan.pk)
    leaves = list(switches.filter(
        fabric_class=FabricClassChoices.MANAGED,
        topology_mode=TopologyModeChoices.SPINE_LEAF,
        hedgehog_role=HedgehogRoleChoices.SERVER_LEAF,
        port_zones__zone_type=PortZoneTypeChoices.OOB,
    ).distinct())
    if not leaves:
        return True
    spines = switches.filter(fabric_name__in={leaf.fabric_name for leaf in leaves},
                             hedgehog_role=HedgehogRoleChoices.SPINE)
    automatic = [row for row in [*leaves, *spines] if row.override_quantity is None]
    if allow_uncalculated and any(row.calculated_quantity is None for row in automatic):
        return False
    # Check leaves first. The ordinary spine calculation reads their saved
    # effective counts, including deliberate overrides.
    for row in automatic:
        calculate = (calculate_spine_quantity if row.hedgehog_role == HedgehogRoleChoices.SPINE
                     else calculate_switch_quantity)
        if row.calculated_quantity is None or row.calculated_quantity != calculate(row):
            raise ValidationError(
                'Saved switch quantities do not match the current design. '
                'Run Calculate design before generating devices.',
                code='stale_switch_quantities',
            )

    return True


def validate_connection_policy(connection):
    """Validate the declared scope. Physical capacity belongs to calculation."""
    server = connection.server_class
    zone = connection.target_zone
    leaf = zone.switch_class
    others = PlanServerConnection.objects.filter(server_class__plan_id=server.plan_id).exclude(pk=connection.pk)

    def refuse(message):
        raise ValidationError({'rack_policy': message})

    if not connection.rack_policy:
        if others.filter(target_zone__switch_class=leaf).exclude(rack_policy='').exists():
            refuse('A management switch with a rack policy must have a dedicated connection.')
        return
    if connection.rack_policy != PlanServerConnection.ONE_LOCAL:
        refuse('Unknown rack policy.')
    if connection.port_type != 'ipmi' or zone.zone_type != 'oob':
        refuse('Select an IPMI connection to a management OOB zone.')
    if (connection.ports_per_connection != 1 or connection.hedgehog_conn_type != 'unbundled'
            or connection.distribution != 'same-switch' or connection.rail is not None):
        refuse('Use one unbundled IPMI port, same-switch distribution and no rail.')
    if not server.place_in_racks or not server.servers_per_rack or server.membership_only:
        refuse('Configure positioned server racks and servers per rack first.')
    if (not leaf.fabric_name.strip() or leaf.hedgehog_role != 'server-leaf'
            or leaf.topology_mode != 'spine-leaf' or leaf.fabric_class != 'managed'):
        refuse('Choose a named management fabric with a managed spine-leaf topology and a server leaf.')
    if (leaf.override_quantity is not None or leaf.mclag_pair or leaf.redundancy_type
            or leaf.redundancy_group or leaf.groups):
        refuse('Use a standalone management leaf without a quantity override or redundancy group.')
    if (zone.allocation_strategy != 'sequential' or not zone.breakout_option_id
            or zone.breakout_option.logical_ports != 1 or zone.peer_zone_id):
        refuse('Choose a sequential management zone with native ports and no peer target.')
    if others.exclude(rack_policy='').exists() or others.filter(target_zone__switch_class=leaf).exists():
        refuse('This plan requires a single dedicated rack-local management connection.')
