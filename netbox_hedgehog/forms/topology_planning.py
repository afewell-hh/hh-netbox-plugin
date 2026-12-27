"""
Topology Planning Forms (DIET Module)
Forms for BreakoutOption and DeviceTypeExtension models.
"""

import json
from collections import Counter

from django import forms
from django.utils.crypto import constant_time_compare, salted_hmac
from netbox.forms import NetBoxModelForm
from dcim.models import DeviceType, ModuleType
from utilities.forms.fields import DynamicModelChoiceField


# ---------------------------------------------------------------------------
# Transceiver picker label helpers (DIET-460)
# ---------------------------------------------------------------------------

def _xcvr_label(mt) -> str:
    """Single-value description-first label for one ModuleType (no collision check)."""
    if mt is None:
        return '—'
    desc = (mt.description or '').strip()
    if desc:
        return f'{desc} ({mt.model})'
    return f'{mt.manufacturer} {mt.model}'


def _make_xcvr_label_fn(queryset):
    """
    Return a label function for a transceiver ModelChoiceField.

    Pre-scans *queryset* to detect description collisions. When two or more
    ModuleTypes in the queryset share the same non-empty description, the
    returned label function appends ``[manufacturer]`` to disambiguate.

    Usage::

        qs = ModuleType.objects.filter(...).select_related('manufacturer')
        field.label_from_instance = _make_xcvr_label_fn(qs)
    """
    # Count descriptions across the queryset (blank descriptions never collide)
    desc_counts: Counter = Counter()
    for mt in queryset:
        desc = (mt.description or '').strip()
        if desc:
            desc_counts[desc] += 1

    def label_fn(mt) -> str:
        desc = (mt.description or '').strip()
        if not desc:
            return f'{mt.manufacturer} {mt.model}'
        if desc_counts[desc] > 1:
            return f'{desc} ({mt.model}) [{mt.manufacturer}]'
        return f'{desc} ({mt.model})'

    return label_fn

from ..models.topology_planning import (
    BreakoutOption,
    DeviceTypeExtension,
    TopologyPlan,
    PlanServerClass,
    PlanServerNIC,
    PlanSwitchClass,
    PlanServerConnection,
    SwitchPortZone,
)
from ..choices import ConnectionDistributionChoices, FabricClassChoices, CageTypeChoices, MediumChoices, ConnectorChoices
from ..services._fabric_utils import _legacy_fabric_name_to_class


class BreakoutOptionForm(NetBoxModelForm):
    """
    Form for creating and editing BreakoutOptions.

    BreakoutOptions define how physical ports can be broken out into multiple
    logical ports (e.g., 1x800G -> 2x400G, 4x200G, or 8x100G).
    """

    class Meta:
        model = BreakoutOption
        fields = [
            'breakout_id',
            'from_speed',
            'logical_ports',
            'logical_speed',
            'tags',
        ]
        help_texts = {
            'breakout_id': "Unique identifier (e.g., '2x400g', '4x200g')",
            'from_speed': "Native port speed in Gbps (e.g., 800 for 800G)",
            'logical_ports': "Number of logical ports after breakout",
            'logical_speed': "Speed per logical port in Gbps",
        }


class DeviceTypeExtensionForm(NetBoxModelForm):
    """
    Form for creating and editing DeviceTypeExtensions.

    DeviceTypeExtensions add Hedgehog-specific metadata to NetBox DeviceTypes,
    including supported breakout options, MCLAG capability, and fabric roles.
    """

    device_type = DynamicModelChoiceField(
        queryset=DeviceType.objects.all(),
        label='Device Type',
        help_text='Select the NetBox DeviceType to add Hedgehog metadata to'
    )

    hedgehog_roles = forms.MultipleChoiceField(
        choices=[
            ('spine', 'Spine'),
            ('server-leaf', 'Server Leaf'),
            ('border-leaf', 'Border Leaf'),
            ('virtual', 'Virtual/Management'),
        ],
        widget=forms.CheckboxSelectMultiple,
        required=False,
        help_text='Select all roles this device type can fulfill in Hedgehog fabrics'
    )

    class Meta:
        model = DeviceTypeExtension
        fields = [
            'device_type',
            'mclag_capable',
            'hedgehog_roles',
            'supported_breakouts',
            'native_speed',
            'uplink_ports',
            'notes',
            'tags',
        ]
        widgets = {
            'supported_breakouts': forms.Textarea(attrs={'rows': 3, 'placeholder': '["1x800g", "2x400g", "4x200g"]'}),
            'notes': forms.Textarea(attrs={'rows': 4}),
        }
        help_texts = {
            'device_type': 'NetBox DeviceType this metadata applies to',
            'mclag_capable': 'Whether this device supports MCLAG (Multi-Chassis Link Aggregation)',
            'supported_breakouts': 'JSON list of supported breakout IDs (e.g., ["1x800g", "2x400g"])',
            'native_speed': 'Native port speed in Gbps (e.g., 800 for 800G)',
            'uplink_ports': 'Default number of uplink ports to reserve for spine connections',
            'notes': 'Additional Hedgehog-specific notes about this device type',
        }


# =============================================================================
# Topology Plan Forms (DIET-004)
# =============================================================================

class TopologyPlanForm(NetBoxModelForm):
    """
    Form for creating and editing TopologyPlans.

    TopologyPlans are the top-level container for network designs, containing
    server classes, switch classes, and connection specifications.
    """

    class Meta:
        model = TopologyPlan
        fields = [
            'name',
            'customer_name',
            'description',
            'status',
            'notes',
            'tags',
        ]
        widgets = {
            'description': forms.Textarea(attrs={'rows': 4}),
            'notes': forms.Textarea(attrs={'rows': 4}),
        }
        help_texts = {
            'name': "Plan name (e.g., 'Cambium 2MW', '128-GPU Training Cluster')",
            'customer_name': 'Customer or project name (optional)',
            'description': 'Detailed description of the topology plan',
            'status': 'Current status of the plan',
            'notes': 'Additional notes about this plan',
        }


class PlanServerClassForm(NetBoxModelForm):
    """
    Form for creating and editing PlanServerClasses.

    Server classes define groups of identical servers with their quantities
    and connection requirements. Quantity is the primary user input that
    drives switch quantity calculations.
    """

    plan = forms.ModelChoiceField(
        queryset=TopologyPlan.objects.all(),
        label='Topology Plan',
        help_text='Select the topology plan this server class belongs to'
    )

    server_device_type = forms.ModelChoiceField(
        queryset=DeviceType.objects.all(),
        label='Server Device Type',
        help_text='Select the NetBox DeviceType for this server model'
    )

    class Meta:
        model = PlanServerClass
        fields = [
            'plan',
            'server_class_id',
            'description',
            'category',
            'quantity',
            'gpus_per_server',
            'server_device_type',
            'place_in_racks',
            'servers_per_rack',
            'membership_only',
            'notes',
            'tags',
        ]
        widgets = {
            'notes': forms.Textarea(attrs={'rows': 3}),
        }
        help_texts = {
            'server_class_id': "Unique identifier (e.g., 'INF-B200', 'GPU-001')",
            'description': 'Human-readable description of this server class',
            'category': 'Server category (GPU, Storage, Infrastructure)',
            'quantity': 'Number of servers in this class (PRIMARY INPUT)',
            'gpus_per_server': 'Number of GPUs per server (0 for non-GPU servers)',
            'server_device_type': 'Optional reference to NetBox DeviceType',
            'place_in_racks': 'Opt in to automatic rack placement for this class',
            'servers_per_rack': 'Servers per rack (required when rack placement is enabled)',
            'membership_only': 'Assign racks without U positions (for zero-height types)',
            'notes': 'Additional notes about this server class',
        }


class PlanSwitchClassForm(NetBoxModelForm):
    """
    Form for creating and editing PlanSwitchClasses (DIET-165 Phase 5).

    Switch classes define groups of identical switches. Their quantities are
    automatically calculated based on server port demand, but can be manually
    overridden via the override_quantity field.

    Redundancy fields (redundancy_type/redundancy_group) replace deprecated mclag_pair.
    """

    plan = forms.ModelChoiceField(
        queryset=TopologyPlan.objects.all(),
        label='Topology Plan',
        help_text='Select the topology plan this switch class belongs to'
    )

    device_type_extension = forms.ModelChoiceField(
        queryset=DeviceTypeExtension.objects.select_related('device_type', 'device_type__manufacturer'),
        label='Device Type (with Hedgehog Extension)',
        help_text='Select the switch DeviceType with Hedgehog metadata'
    )

    fabric_name = forms.CharField(
        label='Fabric Name',
        required=True,
        help_text='User-defined fabric name used to partition switch-to-switch and scoped exports.',
    )

    fabric_class = forms.ChoiceField(
        label='Fabric Class',
        choices=[('', '---------')] + list(FabricClassChoices.CHOICES),
        required=True,
        initial='',
        help_text='Required explicit selection. Managed exports as Switch CRDs; unmanaged exports as Server surrogates.',
    )

    def __init__(self, *args, **kwargs):
        data = kwargs.get('data')
        if data is not None and hasattr(data, 'copy'):
            mutable_data = data.copy()
            if not mutable_data.get('fabric_name') and mutable_data.get('fabric'):
                mutable_data['fabric_name'] = mutable_data['fabric']
            if not mutable_data.get('fabric_class') and mutable_data.get('fabric'):
                mutable_data['fabric_class'] = _legacy_fabric_name_to_class(mutable_data['fabric'])
            kwargs['data'] = mutable_data
        super().__init__(*args, **kwargs)

    class Meta:
        model = PlanSwitchClass
        fields = [
            'plan',
            'switch_class_id',
            'fabric_name',
            'fabric_class',
            'hedgehog_role',
            'device_type_extension',
            'topology_mode',
            'redundancy_type',
            'redundancy_group',
            'uplink_ports_per_switch',
            'mclag_pair',
            'override_quantity',
            'notes',
            'tags',
        ]
        widgets = {
            'notes': forms.Textarea(attrs={'rows': 3}),
        }
        help_texts = {
            'switch_class_id': "Unique identifier (e.g., 'fe-gpu-leaf', 'be-spine')",
            'fabric_name': 'User-defined fabric name used for partitioning and scoped export discovery.',
            'fabric_class': 'Behavioral class that controls whether switches export as managed switches or unmanaged surrogates.',
            'hedgehog_role': 'Hedgehog role (Spine, Server Leaf, Border Leaf)',
            'device_type_extension': 'Switch model with Hedgehog-specific metadata',
            'redundancy_type': 'Redundancy mode (MCLAG=even pairs with peer link, ESLAG=2-4 switches without peer link)',
            'redundancy_group': 'Redundancy group name (must match a SwitchGroup). Required if redundancy_type is set.',
            'uplink_ports_per_switch': '[DEPRECATED] Number of uplink ports per switch. Use SwitchPortZone with zone_type="uplink" instead. This field will be removed in v3.0.',
            'mclag_pair': '[DEPRECATED] Use redundancy_type="mclag" instead. This field will be removed in v3.0.',
            'override_quantity': 'Manual override of calculated quantity (leave empty to use calculated value). Must satisfy redundancy constraints (MCLAG=even, ESLAG=2-4).',
            'notes': 'Additional notes about this switch class',
        }


# =============================================================================
# =============================================================================
# PlanServerNIC Form (DIET-294)
# =============================================================================

class PlanServerNICForm(NetBoxModelForm):
    """
    Form for creating and editing PlanServerNICs (DIET-294).

    One PlanServerNIC represents one physical NIC/DPU card slot.
    The generator creates exactly one NetBox Module per PlanServerNIC.
    """

    server_class = forms.ModelChoiceField(
        queryset=PlanServerClass.objects.all(),
        label='Server Class',
        help_text='Server class this NIC belongs to',
    )

    module_type = DynamicModelChoiceField(
        queryset=ModuleType.objects.all(),
        label='Module Type',
        help_text='NetBox ModuleType for this NIC (must have InterfaceTemplates defined)',
    )

    class Meta:
        model = PlanServerNIC
        fields = [
            'server_class',
            'nic_id',
            'module_type',
            'description',
            'tags',
        ]
        widgets = {
            'description': forms.Textarea(attrs={'rows': 3}),
        }
        help_texts = {
            'nic_id': (
                "Unique NIC slot identifier within this server class "
                "(e.g., 'nic-fe', 'nic-be-rail-0'). "
                "Used as ModuleBay name and interface name prefix. "
                "Alphanumeric, hyphens, underscores only; must start with alphanumeric."
            ),
        }


# =============================================================================
# PlanServerConnection Form (DIET-005)
# =============================================================================

class PlanServerConnectionForm(NetBoxModelForm):
    """
    Form for creating and editing PlanServerConnections (DIET-173 Phase 5).

    Server connections define how servers connect to switches, including
    NIC module type selection, port index specification, connection types,
    and distribution strategies.

    Implements clean-break NIC modeling with required nic_module_type
    and port_index fields following NetBox Module patterns.
    """

    rack_scope = forms.CharField(required=False, widget=forms.HiddenInput)

    class Meta:
        model = PlanServerConnection
        fields = [
            'server_class',
            'connection_id',
            'connection_name',
            'nic',
            'port_index',
            'ports_per_connection',
            'hedgehog_conn_type',
            'distribution',
            'rack_policy',
            'target_zone',
            'speed',
            'rail',
            'port_type',
            'transceiver_module_type',
            'tags',
        ]
        widgets = {
            'connection_name': forms.TextInput(attrs={'placeholder': 'frontend, backend-rail-0, etc.'}),
        }
        help_texts = {
            'nic': (
                'Physical NIC card this connection uses. '
                'The NIC must belong to the same server class.'
            ),
            'port_index': (
                'Zero-based port index on the NIC (0 for first port, 1 for second port). '
                'Used to select which physical port on the NIC to use for this connection.'
            ),
            'transceiver_module_type': (
                'Server-side transceiver for this port. '
                'Must have the Network Transceiver profile. Optional — null means no module placed.'
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self._rack_scope = ''
        # Resolve server_class from instance or submitted data
        server_class = None

        if self.instance and self.instance.pk and self.instance.server_class_id:
            try:
                server_class = self.instance.server_class
            except Exception:
                pass
        else:
            server_class_id = self.data.get('server_class') or self.initial.get('server_class')
            if server_class_id:
                try:
                    server_class = PlanServerClass.objects.get(pk=server_class_id)
                except (PlanServerClass.DoesNotExist, ValueError):
                    pass

        if server_class:
            plan = server_class.plan
            # Filter target_zone to the same plan
            self.fields['target_zone'].queryset = SwitchPortZone.objects.filter(
                switch_class__plan=plan, zone_type__in=['server', 'oob']
            ).select_related('switch_class')
            self.fields['target_zone'].help_text = f'Server/OOB zones from plan: {plan.name}'
            # Filter nic to the same server_class
            self.fields['nic'].queryset = PlanServerNIC.objects.filter(
                server_class=server_class
            )
            self.fields['nic'].help_text = f'NICs for server class: {server_class.server_class_id}'
            self._bind_rack_scope(server_class)
        else:
            # DIET-645 (#618 finding G8): with no resolvable server class there is
            # no in-scope choice to offer. Leaving the default querysets in place
            # made the add form present every NIC and zone in the install, so a
            # user could select an option the form itself offered and have it
            # rejected on submit with Django's generic "Select a valid choice".
            # Offer nothing and explain the prerequisite instead. This is a
            # presentation-scoping change only: the POST path re-resolves
            # server_class from submitted data and the edit path resolves it from
            # the instance, so real choices are restored whenever scope is known.
            # Model/API integrity validation is unchanged.
            self.fields['target_zone'].queryset = SwitchPortZone.objects.none()
            self.fields['nic'].queryset = PlanServerNIC.objects.none()
            self.fields['target_zone'].help_text = (
                'Select a server class first. Target zone must be from the same plan.'
            )
            self.fields['nic'].help_text = (
                'Select a server class first. NIC must belong to the same server class.'
            )

        # Filter transceiver_module_type to Network Transceiver profile only (DIET-334).
        # Wire description-first labels (DIET-460).
        from dcim.models import ModuleType, ModuleTypeProfile
        xcvr_profile = ModuleTypeProfile.objects.filter(name='Network Transceiver').first()
        if xcvr_profile:
            xcvr_qs = ModuleType.objects.filter(
                profile=xcvr_profile
            ).select_related('manufacturer').order_by('manufacturer__name', 'model')
            self.fields['transceiver_module_type'].queryset = xcvr_qs
            self.fields['transceiver_module_type'].label_from_instance = _make_xcvr_label_fn(xcvr_qs)
        else:
            self.fields['transceiver_module_type'].queryset = ModuleType.objects.none()
        # transceiver_module_type is optional — null means no module placed.
        self.fields['transceiver_module_type'].required = False
        self.fields['transceiver_module_type'].help_text = (
            'Server-side transceiver for this port (optional). '
            'The switch-side transceiver is set on the zone. '
            'Leave blank if transceiver intent is not yet specified.'
        )

    def _bind_rack_scope(self, server):
        """Bind confirmation to the same draft and input choices on GET and POST."""
        zones = self.fields['target_zone'].queryset.order_by('pk')
        nics = self.fields['nic'].queryset.order_by('pk')
        targets = list(zones.values_list(
            'pk', 'switch_class_id', 'switch_class__switch_class_id', 'switch_class__fabric_name',
            'switch_class__fabric_class', 'switch_class__topology_mode', 'zone_name', 'zone_type',
            'port_spec', 'breakout_option_id', 'allocation_strategy',
        ))
        inputs = [
            server.plan_id, server.pk, self.instance.pk, self.instance.rack_policy,
            self.instance.nic_id, self.instance.target_zone_id, self.instance.port_index,
            server.place_in_racks, server.servers_per_rack, server.membership_only,
            list(nics.values_list('pk', 'nic_id', 'module_type_id')), targets,
        ]
        self._rack_scope = salted_hmac(
            'netbox_hedgehog.rack_scope.v1', json.dumps(inputs), algorithm='sha256',
        ).hexdigest()
        self.initial['rack_scope'] = self._rack_scope
        self.fields['target_zone'].label_from_instance = lambda zone: (
            f'{zone} ({zone.switch_class.fabric_name}, {zone.switch_class.topology_mode}, {zone.port_spec})'
        )
        self.fields['rack_policy'].help_text = (
            'Confirm the selected IPMI port and named management spine-leaf fabric. '
            'One switch per occupied rack is draft-only. Calculation and generation are unavailable for this choice.'
        )

    def clean(self):
        """Validate form data including interface selection"""
        from django.core.exceptions import ValidationError as DjangoValidationError

        # Call parent clean - it modifies self.cleaned_data in place
        super().clean()

        # Use self.cleaned_data instead of return value from super().clean()
        distribution = self.cleaned_data.get('distribution')
        rail = self.cleaned_data.get('rail')
        server_class = self.cleaned_data.get('server_class')

        policy = self.cleaned_data.get('rack_policy')
        if self.instance.rack_policy and 'rack_policy' not in self.data:
            self.add_error('rack_policy', 'Choose a rack policy explicitly to change this connection.')
        elif (policy or self.instance.rack_policy) and not self._errors:
            if (not self._rack_scope or not constant_time_compare(
                    self.cleaned_data.get('rack_scope', ''), self._rack_scope)):
                self.add_error('rack_policy', 'The displayed rack scope changed. Reopen the form and select again.')

        # Rail validation: required only for rail-optimized distribution
        if distribution == ConnectionDistributionChoices.RAIL_OPTIMIZED:
            if rail is None or rail == '':  # rail can be 0, but not None or empty string
                self.add_error('rail', 'Rail is required when distribution is set to rail-optimized.')

        # Interface validation is handled by model.clean()
        # Create temporary instance to validate
        if self.cleaned_data and not self._errors:
            # Use existing instance if available (edit mode), otherwise create temp
            if self.instance and self.instance.pk:
                # Update existing instance with form data for validation
                for key, value in self.cleaned_data.items():
                    if key == 'tags':
                        continue
                    if hasattr(self.instance, key):
                        setattr(self.instance, key, value)
                temp_instance = self.instance
                if temp_instance.custom_field_data is None:
                    temp_instance.custom_field_data = {}
            else:
                # Create new temporary instance
                temp_instance = PlanServerConnection(**{
                    k: v for k, v in self.cleaned_data.items()
                    if k != 'tags' and k in [f.name for f in PlanServerConnection._meta.get_fields()]
                })
                # Initialize custom_field_data to avoid AttributeError in NetBox model clean()
                if temp_instance.custom_field_data is None:
                    temp_instance.custom_field_data = {}

            try:
                temp_instance.clean()
            except DjangoValidationError as e:
                # Surface model validation errors to form
                if hasattr(e, 'message_dict'):
                    for field, errors in e.message_dict.items():
                        for error in errors:
                            self.add_error(field, error)
                elif hasattr(e, 'messages'):
                    for error in e.messages:
                        self.add_error(None, error)

        # Note: Cross-plan validation is handled by queryset filtering in __init__()
        # Django's form validation will reject any target_switch_class not in the filtered queryset

        # Don't return anything - NetBoxModelForm.clean() returns None


# =============================================================================
# SwitchPortZone Form (DIET-011)
# =============================================================================

class SwitchPortZoneFilterForm(forms.Form):
    """
    GET-only context/filter form for the Switch Port Zones list (#729).

    ``plan`` is a ChoiceField built from the plans the user may view, plus the
    explicit ``all`` option. An inaccessible, nonexistent or malformed value is
    a plain "Select a valid choice" error that never names hidden objects.
    ``switch_class`` is constrained to the selected plan context.
    """

    ALL_PLANS = 'all'

    plan = forms.ChoiceField(required=False, label='Topology Plan')
    switch_class = forms.ModelChoiceField(
        queryset=PlanSwitchClass.objects.none(),
        required=False,
        label='Switch Class',
        empty_label='Any switch class',
        error_messages={
            'invalid_choice': 'Select a switch class that belongs to the selected plan.',
        },
    )
    q = forms.CharField(required=False, max_length=100, label='Zone name')

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        if user is not None:
            plans = TopologyPlan.objects.restrict(user, 'view')
            switch_classes = PlanSwitchClass.objects.restrict(user, 'view').filter(plan__in=plans)
        else:
            plans = TopologyPlan.objects.none()
            switch_classes = PlanSwitchClass.objects.none()

        self.plans_by_pk = {str(p.pk): p for p in plans.order_by('name')}
        self.fields['plan'].choices = (
            [('', 'Select a topology plan'), (self.ALL_PLANS, 'All plans')]
            + [(pk, p.name) for pk, p in self.plans_by_pk.items()]
        )

        raw_plan = (self.data.get('plan') or '').strip() if self.is_bound else ''
        switch_classes = switch_classes.select_related('plan').order_by('plan__name', 'switch_class_id')
        label_with_plan = False
        if raw_plan == self.ALL_PLANS:
            label_with_plan = True
        elif raw_plan in self.plans_by_pk:
            switch_classes = switch_classes.filter(plan_id=int(raw_plan))
        else:
            switch_classes = switch_classes.none()
        sc_field = self.fields['switch_class']
        sc_field.queryset = switch_classes
        if label_with_plan:
            sc_field.label_from_instance = lambda sc: f'{sc.plan.name} / {sc.switch_class_id}'
        else:
            sc_field.label_from_instance = lambda sc: sc.switch_class_id

        self.fields['plan'].widget.attrs['class'] = 'form-select'
        self.fields['switch_class'].widget.attrs['class'] = 'form-select'
        self.fields['q'].widget.attrs['class'] = 'form-control'

    def get_plan(self):
        """Selected TopologyPlan (None for unselected or All plans)."""
        if not self.is_valid():
            return None
        return self.plans_by_pk.get(self.cleaned_data.get('plan') or '')

    @property
    def all_plans_selected(self):
        return self.is_valid() and self.cleaned_data.get('plan') == self.ALL_PLANS


class SwitchPortZoneForm(NetBoxModelForm):
    """
    Form for creating and editing SwitchPortZones.

    ``scoped(user, plan_id)`` returns a per-request subclass that limits the
    Switch Class choices on *add* to what the user may view (and to one plan
    when a ``?plan=`` context is supplied). Unscoped use keeps the legacy
    behavior.
    """

    scope_user = None
    scope_plan_id = None
    scope_switch_class_id = None
    context_error = None

    @classmethod
    def scoped(cls, user, plan_id=None, switch_class_id=None):
        return type(cls)(cls.__name__, (cls,), {
            'scope_user': user,
            'scope_plan_id': plan_id,
            'scope_switch_class_id': switch_class_id,
        })

    switch_class = forms.ModelChoiceField(
        queryset=PlanSwitchClass.objects.all(),
        label='Switch Class',
        help_text='Switch class this port zone belongs to',
    )

    breakout_option = forms.ModelChoiceField(
        queryset=BreakoutOption.objects.all(),
        label='Breakout Option',
        required=False,
        help_text='Optional breakout option for logical ports',
    )

    class Meta:
        model = SwitchPortZone
        fields = [
            'switch_class',
            'zone_name',
            'zone_type',
            'port_spec',
            'breakout_option',
            'allocation_strategy',
            'allocation_order',
            'priority',
            'transceiver_module_type',
            'tags',
        ]
        widgets = {
            'allocation_order': forms.Textarea(attrs={'rows': 2}),
        }
        help_texts = {
            'zone_name': "Zone name (e.g., 'server-ports', 'spine-uplinks')",
            'port_spec': "Port specification (e.g., '1-48', '1-32:2', '1,3,5')",
            'allocation_order': 'JSON list of port numbers used when strategy is custom',
            'transceiver_module_type': (
                'Switch-side transceiver for ports in this zone (optional). '
                'Must have the Network Transceiver profile. '
                'For server zones: the server-side pairing transceiver is set on the server connection. '
                'For uplink/fabric zones: controls switch-to-switch transceivers '
                '(visible in Switch-Fabric Link Review).'
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._scope_switch_class_choices()
        # Filter transceiver_module_type to Network Transceiver profile only (DIET-334).
        # Wire description-first labels (DIET-460).
        from dcim.models import ModuleType, ModuleTypeProfile
        xcvr_profile = ModuleTypeProfile.objects.filter(name='Network Transceiver').first()
        if xcvr_profile:
            xcvr_qs = ModuleType.objects.filter(
                profile=xcvr_profile
            ).select_related('manufacturer').order_by('manufacturer__name', 'model')
            self.fields['transceiver_module_type'].queryset = xcvr_qs
            self.fields['transceiver_module_type'].label_from_instance = _make_xcvr_label_fn(xcvr_qs)
        else:
            self.fields['transceiver_module_type'].queryset = ModuleType.objects.none()
        # transceiver_module_type is optional — null means no module placed.
        self.fields['transceiver_module_type'].required = False

    def _scope_switch_class_choices(self):
        """Limit Switch Class choices to the visible parent/switch/context (#729).

        Choices are always the intersection of switch classes the user may view
        and whose parent plan the user may view. On add, a ``plan`` and/or
        ``switch_class`` context further constrains choices (GET and POST, as
        the form posts back to the same URL); a hidden, invalid or mismatched
        context yields no choices, never a fallback to everything. On edit the
        context is ignored so the existing parent is never silently changed and
        stays selectable. Unscoped use (no ``scope_user``) keeps legacy behavior.
        """
        user = self.scope_user
        if user is None:
            return
        from django.db.models import Q

        if not user.is_authenticated:
            self.fields['switch_class'].queryset = PlanSwitchClass.objects.none()
            return
        visible_plans = TopologyPlan.objects.restrict(user, 'view')
        qs = PlanSwitchClass.objects.restrict(user, 'view').filter(plan__in=visible_plans)
        if self.instance.pk:
            # NetBox's ObjectEditView.get passes the GET query string as form
            # ``initial``, which overrides the instance value. On an unbound
            # edit form, force the real parent so ?switch_class=B cannot change
            # what is displayed or ordinarily saved. Bound POSTs are untouched.
            if not self.is_bound:
                self.initial['switch_class'] = self.instance.switch_class_id
            qs = PlanSwitchClass.objects.filter(
                Q(pk__in=qs.values('pk')) | Q(pk=self.instance.switch_class_id)
            )
        else:
            has_context = False
            for raw, lookup in (
                (self.scope_plan_id, 'plan_id'),
                (self.scope_switch_class_id, 'pk'),
            ):
                if raw in (None, ''):
                    continue
                has_context = True
                text = str(raw).strip()
                if text.isascii() and text.isdigit():
                    qs = qs.filter(**{lookup: int(text)})
                else:
                    qs = qs.none()
            if has_context and not qs.exists():
                self.context_error = (
                    'The requested plan or switch class context is not valid or not available.'
                )
        self.fields['switch_class'].queryset = qs.select_related('plan').order_by(
            'plan__name', 'switch_class_id'
        )
