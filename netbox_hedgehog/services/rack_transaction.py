"""Private, rollback-only physical proof. No dispatch, persistence mode or public caller.

A savepoint around the whole proof protects even normal exit. Each replacement
has a second savepoint so a failed operation can be inspected and retried.
The proof admits only witnessed inventory, never historical inventory.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import connections, transaction
from django.db.models import Q
from django.db.models.deletion import get_candidate_relations_to_delete

from dcim.models import (
    Cable, Device, DeviceRole, DeviceType, InterfaceTemplate, ModuleType, Rack, Site,
)
from extras.models import Tag
from netbox.authentication import ObjectPermissionBackend

from netbox_hedgehog.models.topology_planning import (
    BreakoutOption, DeviceTypeExtension, GenerationState, NamingTemplate, PlanLocalityRange,
    PlanMCLAGDomain, PlanMeshLink, PlanServerConnection, PlanServerNIC, SwitchPortZone, TopologyPlan,
)

from ._rack_footprint import Footprint, capture, frozen, locked, refuse
from .device_generator import DeviceGenerator, _pooled_observer
from .nic_cage_layout import has_layout
from .rack_calculation import Refused, resolve_rack_plan
from .rack_preflight import inspect_destination


_active = ContextVar('rack_proof', default=None)
_RIGHTS = ('add_device', 'delete_device', 'add_interface', 'add_cable', 'delete_cable', 'add_rack', 'delete_rack')


@dataclass(frozen=True)
class _Admission:
    scope: object
    revision: int
    inputs: str
    footprint: Footprint | None
    assignments: tuple


def _authorized(plan_id, actor_id):
    user = get_user_model().objects.select_for_update().filter(pk=actor_id, is_active=True).first()
    plan = TopologyPlan.objects.select_for_update().filter(pk=plan_id).first()
    if not user or not plan or not user.has_perm('netbox_hedgehog.change_topologyplan', plan):
        raise PermissionDenied
    if not user.is_superuser:
        # A model-level has_perm succeeds even for a grant restricted to
        # a different site. New objects have no PK to check here, so this
        # private proof requires an unrestricted alternative for each action.
        grants = ObjectPermissionBackend().get_all_permissions(user)
        for right in _RIGHTS:
            permission = 'dcim.' + right
            if permission not in grants or not user.has_perm(permission):
                raise PermissionDenied
            # NetBox combines alternatives with OR. No filters, a null
            # alternative or an empty object each allows the entire model.
            filters = grants[permission]
            if filters and None not in filters and {} not in filters:
                raise PermissionDenied
    from .rack_history import has_private_history
    if has_private_history([plan_id]):
        refuse('ownership')
    state = GenerationState.objects.select_for_update().filter(plan_id=plan_id).first()
    if state and state.status in ('queued', 'in_progress'):
        refuse('busy')
    return plan


def _inputs(plan, actor_id):
    """Lock existing dependencies in a fixed order. Capture values, not just
    rendered output or saved quantities. No exclusion claim for new inserts.
    """
    evidence = {'version': 1, 'actor': actor_id}

    def read(query):
        rows = locked(query)
        evidence[query.model._meta.label] = [
            {f.attname: getattr(row, f.attname) for f in row._meta.concrete_fields} for row in rows
        ]
        return rows

    read(TopologyPlan.objects.filter(pk=plan.pk))
    read(GenerationState.objects.filter(plan=plan))
    servers = read(plan.server_classes.all())
    switches = read(plan.switch_classes.all())
    nics = read(PlanServerNIC.objects.filter(server_class__in=servers))
    links = read(PlanServerConnection.objects.filter(server_class__in=servers))
    zones = read(SwitchPortZone.objects.filter(switch_class__in=switches))
    read(BreakoutOption.objects.filter(pk__in=[z.breakout_option_id for z in zones]))
    read(NamingTemplate.objects.filter(Q(plan=plan) | Q(plan=None)))
    extensions = read(DeviceTypeExtension.objects.filter(pk__in=[s.device_type_extension_id for s in switches]))
    device_types = read(DeviceType.objects.filter(pk__in=[
        *(s.server_device_type_id for s in servers), *(e.device_type_id for e in extensions),
    ]))
    modules = read(ModuleType.objects.filter(pk__in=[n.module_type_id for n in nics]))
    templates = read(InterfaceTemplate.objects.filter(
        Q(device_type__in=device_types) | Q(module_type__in=modules)
    ))
    read(Site.objects.filter(Q(slug=DeviceGenerator.DEFAULT_SITE_SLUG) | Q(name=DeviceGenerator.DEFAULT_SITE_NAME)))
    read(Tag.objects.filter(slug=DeviceGenerator.DEFAULT_TAG_SLUG))
    read(DeviceRole.objects.filter(slug__in=('leaf', 'spine', 'server')))
    mesh = read(PlanMeshLink.objects.filter(plan=plan))
    domains = read(PlanMCLAGDomain.objects.filter(plan=plan))

    if (mesh or domains or any(r.transceiver_module_type_id for r in links + zones)
            or any(has_layout(m) for m in modules)):
        refuse('unsupported')
    # This stage models native switch interfaces and explicit NIC cards only.
    for model, owners in ((DeviceType, device_types), (ModuleType, modules)):
        for rel in get_candidate_relations_to_delete(model._meta):
            child = rel.related_model
            if child is not InterfaceTemplate and child.__name__.endswith('Template'):
                if child._base_manager.filter(**{rel.field.name + '__in': owners}).exists():
                    refuse('unsupported')
    host_types = {s.server_device_type_id for s in servers}
    if any(t.device_type_id in host_types for t in templates):
        refuse('unsupported')
    names = set()
    for nic in nics:
        ports = [t for t in templates if t.module_type_id == nic.module_type_id]
        if not ports or not nic.nic_id.strip():
            refuse('port')
        for port in ports:
            name = f'{nic.nic_id}-{port.name}'
            if not port.name.strip() or len(name) > 64 or '{' in name or '}' in name or name in names:
                refuse('port')
            names.add(name)
    return frozen(evidence)


def _cleanup(scope):
    """Use only IDs frozen and rechecked within the current operation."""
    scope.check()
    if _active.get() is not scope or not scope.writing:
        refuse('scope')
    previous = scope.previous
    if previous:
        for model, ids in ((PlanLocalityRange, previous.locality), (Cable, previous.cables),
                           (Device, previous.devices), (Rack, previous.racks)):
            model.objects.filter(pk__in=ids).delete()


class _OrdinaryWitness:
    def __init__(self, session):
        self.session = session
        self.started = False
        self.result = None

    def start(self, plan):
        self.session.check()
        if self.started or plan.pk != self.session.plan_id:
            refuse('scope')
        self.session.authorize()
        if capture(plan) or GenerationState.objects.filter(plan=plan).exists():
            refuse('ownership')
        if plan.server_classes.count() != 1:
            refuse('unsupported')
        _inputs(plan, self.session.actor_id)
        self.started = True

    def finish(self, plan, devices, cables, racks):
        self.session.check()
        if not self.started or self.result or plan.pk != self.session.plan_id:
            refuse('scope')
        roots = {Rack: [r for group in racks.values() for r in group], Device: devices, Cable: cables}
        self.result = capture(plan, roots=roots)


class _Proof:
    def __init__(self, plan_id, actor_id, db):
        self.plan_id = plan_id
        self.actor_id = actor_id
        self.db = db
        self.connection = db.connection
        self.boundary = db.atomic_blocks[-1]
        self.previous = None
        self.revision = 0
        self.identity = object()
        self.issued = []
        self.writing = False

    def check(self):
        if (_active.get() is not self or connections['default'] is not self.db
                or self.db.connection is not self.connection
                or not any(block is self.boundary for block in self.db.atomic_blocks)):
            refuse('scope')

    def authorize(self):
        self.check()
        return _authorized(self.plan_id, self.actor_id)

    @contextmanager
    def witness_pooled(self):
        plan = self.authorize()
        if self.previous or _pooled_observer.get() is not None or self.writing:
            refuse('scope')
        if capture(plan) or GenerationState.objects.filter(plan=plan).exists():
            refuse('ownership')
        observer = _OrdinaryWitness(self)
        with transaction.atomic():
            token = _pooled_observer.set(observer)
            try:
                yield
            finally:
                _pooled_observer.reset(token)
            if (not observer.result or observer.result != capture(plan)
                    or not GenerationState.objects.filter(plan=plan, status='generated').exists()):
                refuse('ownership')
        self.previous = observer.result
        self.revision += 1

    def _resolve(self, expected=None):
        plan = self.authorize()
        if _pooled_observer.get() is not None:
            refuse('scope')
        try:
            inputs = _inputs(plan, self.actor_id)
        except Refused:
            if expected:
                refuse('stale')
            raise
        if expected and (expected.inputs != inputs or expected.revision != self.revision):
            refuse('stale')
        if capture(plan) != self.previous:
            refuse('ownership')
        layout = resolve_rack_plan(plan, save=False)
        if layout.errors:
            if expected:
                refuse('stale')
            raise Refused(*layout.errors)
        if inspect_destination(plan, layout).problem:
            refuse('ownership')
        admission = _Admission(self.identity, self.revision, inputs, self.previous, (
            layout.placements, layout.racks, layout.links, frozen(layout.summary),
        ))
        if expected and expected != admission:
            refuse('stale')
        return admission, plan, layout

    def admit(self):
        if self.writing:
            refuse('scope')
        admission, _, _ = self._resolve()
        self.issued.append(admission)
        return admission

    def replace(self, admission):
        self.check()
        if self.writing or not any(admission is item for item in self.issued):
            refuse('scope')
        self.writing = True
        try:
            with transaction.atomic():
                _, plan, layout = self._resolve(admission)
                _cleanup(self)
                from ._rack_inventory import install
                with DeviceGenerator._cached_custom_field_defaults():
                    roots = install(self, plan, layout)
                result = capture(plan, roots=roots)
                if not result:
                    refuse('ownership')
                self.db.check_constraints()
            self.previous = result
            self.revision += 1
        finally:
            self.writing = False


@contextmanager
def proof(*, plan_id, actor_id):
    """Open only under Django's test transaction on the actual test database."""
    db = connections['default']
    if (db.vendor != 'postgresql' or not db.in_atomic_block or db.needs_rollback
            or not any(getattr(b, '_from_testcase', False) for b in db.atomic_blocks)):
        refuse('scope')
    with db.cursor() as cursor:
        cursor.execute('SELECT current_database()')
        name, = cursor.fetchone()
    if not name.startswith('test_') or name != db.settings_dict['NAME']:
        refuse('scope')
    with transaction.atomic():
        if db.savepoint_ids[-1] is None:
            refuse('scope')
        session = _Proof(plan_id, actor_id, db)
        token = _active.set(session)
        try:
            yield session
        finally:
            _active.reset(token)
            transaction.set_rollback(True)
