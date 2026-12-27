"""Explicit rack intent. Never send an opted-in draft to the pooled allocator."""
from django.core.exceptions import ValidationError

from netbox_hedgehog.models.topology_planning import PlanServerConnection

PENDING = (
    'This draft requires one management switch per occupied rack. '
    'Rack-local allocation is unavailable. Existing distribution cannot enforce this request.'
)


def local_connections(plan):
    return PlanServerConnection.objects.filter(server_class__plan=plan).exclude(rack_policy='')


def require_pooled_plan(plan):
    if local_connections(plan).exists():
        raise ValidationError(PENDING, code='rack_local_unsupported')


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
