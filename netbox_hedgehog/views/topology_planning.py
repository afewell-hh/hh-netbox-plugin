"""
Topology Planning Views (DIET Module)
CRUD views for BreakoutOption, DeviceTypeExtension, and Topology Plan models.
"""

import io
import logging
import re
import zipfile
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.html import format_html
from django.views import View

from dcim.models import Cable, Device, Rack

from netbox.views import generic
from .. import models, tables, forms, choices
from ..forms.native_export import NativeExportForm
from ..models.topology_planning.generation import SYNC_CHANGED, SYNC_IN_SYNC
from ..services.native_wiring import SHAPE, current_generation, native_scopes, native_wiring
from ..services.device_generator import DeviceGenerator
from ..services.rack_policy import (
    PENDING as RACK_PENDING, UNVERIFIED, has_saved_rack_evidence, local_connections, pooled_blocker,
)
from ..utils.topology_calculations import update_plan_calculations
from ..services.yaml_generator import YAMLGenerator, generate_yaml_for_plan
from ..jobs.device_generation import DeviceGenerationJob
from ..services.preflight import check_transceiver_bay_readiness, user_message

logger = logging.getLogger(__name__)


def _require_rack_permissions(request, plan):
    """DIET-607: a plan with any rack-enabled server class requires
    dcim.add_rack / dcim.delete_rack at EVERY generation entry point (generation
    creates/deletes real racks). Enforced on both the sync and unified views so
    the sync path cannot bypass rack RBAC.
    """
    if not plan.server_classes.filter(place_in_racks=True).exists():
        return
    for perm in ('dcim.add_rack', 'dcim.delete_rack'):
        if not request.user.has_perm(perm):
            raise PermissionDenied(
                f"Rack placement requires '{perm}' permission. "
                f"Contact administrator for rack management permissions."
            )


def _require_topologyplan_change_permission(request, plan=None):
    """
    Check change_topologyplan permission.

    Supports both model-level and object-level (ObjectPermission) checks.

    Args:
        request: HTTP request with user
        plan: Optional TopologyPlan instance for object-level permission check

    Raises:
        PermissionDenied: If user lacks permission
    """
    if plan is not None:
        # Object-level permission check (supports ObjectPermission)
        if not request.user.has_perm('netbox_hedgehog.change_topologyplan', plan):
            raise PermissionDenied
    else:
        # Model-level permission check
        if not request.user.has_perm('netbox_hedgehog.change_topologyplan'):
            raise PermissionDenied


def _lock_editable_plan(request, pk):
    """Reject out-of-scope requests before waiting, then check the locked row."""
    _require_topologyplan_change_permission(request, get_object_or_404(models.TopologyPlan, pk=pk))
    plan = get_object_or_404(models.TopologyPlan.objects.select_for_update(), pk=pk)
    _require_topologyplan_change_permission(request, plan)
    return plan


def _generation_is_busy(plan):
    """Observe both owners even if a state or Job is missing. This is not a lock."""
    from ..models.topology_planning import RackAttempt

    if RackAttempt.active_for(plan):
        return True
    state = getattr(plan, 'generation_state', None)
    if state is None:
        return False
    return state.status in (
        choices.GenerationStatusChoices.QUEUED,
        choices.GenerationStatusChoices.IN_PROGRESS,
    )


# BreakoutOption Views
class BreakoutOptionListView(generic.ObjectListView):
    """List view for BreakoutOptions"""
    queryset = models.BreakoutOption.objects.all()
    table = tables.BreakoutOptionTable
    template_name = 'netbox_hedgehog/topology_planning/breakoutoption_list.html'


class BreakoutOptionView(generic.ObjectView):
    """Detail view for a single BreakoutOption"""
    queryset = models.BreakoutOption.objects.all()
    template_name = 'netbox_hedgehog/topology_planning/breakoutoption.html'


class BreakoutOptionEditView(generic.ObjectEditView):
    """Create/Edit view for BreakoutOptions"""
    queryset = models.BreakoutOption.objects.all()
    form = forms.BreakoutOptionForm
    template_name = 'netbox_hedgehog/topology_planning/breakoutoption_edit.html'


class BreakoutOptionDeleteView(generic.ObjectDeleteView):
    """Delete view for BreakoutOptions"""
    queryset = models.BreakoutOption.objects.all()
    template_name = 'netbox_hedgehog/topology_planning/breakoutoption_delete.html'


# DeviceTypeExtension Views
class DeviceTypeExtensionListView(generic.ObjectListView):
    """List view for DeviceTypeExtensions"""
    queryset = models.DeviceTypeExtension.objects.all()
    table = tables.DeviceTypeExtensionTable
    template_name = 'netbox_hedgehog/topology_planning/devicetypeextension_list.html'


class DeviceTypeExtensionView(generic.ObjectView):
    """Detail view for a single DeviceTypeExtension"""
    queryset = models.DeviceTypeExtension.objects.all()
    template_name = 'netbox_hedgehog/topology_planning/devicetypeextension.html'


class DeviceTypeExtensionEditView(generic.ObjectEditView):
    """Create/Edit view for DeviceTypeExtensions"""
    queryset = models.DeviceTypeExtension.objects.all()
    form = forms.DeviceTypeExtensionForm
    template_name = 'netbox_hedgehog/topology_planning/devicetypeextension_edit.html'


class DeviceTypeExtensionDeleteView(generic.ObjectDeleteView):
    """Delete view for DeviceTypeExtensions"""
    queryset = models.DeviceTypeExtension.objects.all()
    template_name = 'netbox_hedgehog/topology_planning/devicetypeextension_delete.html'


# =============================================================================
# TopologyPlan Views (DIET-004)
# =============================================================================

class TopologyPlanListView(generic.ObjectListView):
    """List view for TopologyPlans"""
    queryset = models.TopologyPlan.objects.all()
    table = tables.TopologyPlanTable


class TopologyPlanView(generic.ObjectView):
    """Detail view for a single TopologyPlan"""
    queryset = models.TopologyPlan.objects.all()
    template_name = 'netbox_hedgehog/topologyplan.html'

    def get_extra_context(self, request, instance):
        """Add server classes, switch classes, connections, and permissions to context"""
        # Get all server connections for this plan (via server_class FK)
        server_connections = models.PlanServerConnection.objects.filter(
            server_class__plan=instance
        ).select_related('server_class', 'target_zone', 'target_zone__switch_class')

        # Check if user can generate devices (object-level permission + DCIM perms)
        can_generate_devices = self._can_user_generate_devices(request, instance)

        # "Calculate design" (#727): object-level change permission only, independent
        # of DCIM generation permissions; disabled while generation is busy.
        can_calculate_design = request.user.has_perm(
            'netbox_hedgehog.change_topologyplan', instance
        )
        generation_busy = _generation_is_busy(instance)

        # Calculate expected counts for modal data attributes
        server_classes = instance.server_classes.prefetch_related('connections')
        switch_classes = instance.switch_classes.all()

        server_count = sum(sc.quantity for sc in server_classes)
        switch_count = sum(sc.effective_quantity for sc in switch_classes)
        port_count = sum(
            sc.quantity * connection.ports_per_connection
            for sc in server_classes
            for connection in sc.connections.all()
        )

        expected_device_count = server_count + switch_count
        expected_interface_count = port_count * 2  # Each cable has 2 interfaces
        expected_cable_count = port_count

        # Check if this is first-time generation (no devices exist yet)
        has_existing_devices = (
            hasattr(instance, 'generation_state') and
            instance.generation_state.device_count > 0
        )
        is_first_time = not has_existing_devices
        is_destructive = has_existing_devices

        transceiver_bay_readiness = check_transceiver_bay_readiness(instance)

        # --- Compatibility report preprocessing (#375) ---
        from django.urls import reverse

        show_failure_report = False
        mismatch_rows = []
        bay_error_rows = []

        # Do not resolve names or links from a previous attempt on a held plan.
        rack_pending = pooled_blocker(instance)
        gs = getattr(instance, 'generation_state', None)
        if (
            not rack_pending
            and gs is not None
            and gs.status == choices.GenerationStatusChoices.FAILED
            and gs.mismatch_report  # falsy guard: None and {} both excluded
        ):
            report = gs.mismatch_report
            sweep_entries = report.get('mismatches', [])
            bay_entries = report.get('bay_errors', [])

            if sweep_entries:
                show_failure_report = True
                conn_pks = [e['connection_id'] for e in sweep_entries if 'connection_id' in e]
                conn_labels = {
                    c.pk: c.connection_id
                    for c in models.PlanServerConnection.objects.filter(
                        server_class__plan=instance, pk__in=conn_pks
                    ).only('pk', 'connection_id')
                }
                for entry in sweep_entries:
                    pk = entry.get('connection_id')
                    found = pk is not None and pk in conn_labels
                    label = conn_labels[pk] if found else (f'#{pk}' if pk is not None else '—')
                    url = (
                        reverse('plugins:netbox_hedgehog:planserverconnection_detail', args=[pk])
                        if found else None
                    )
                    mismatch_rows.append({
                        'connection_label': label,
                        'connection_url': url,
                        'server_device': entry.get('server_device', '—'),
                        'switch_port': entry.get('switch_port', '—'),
                        'dimension': entry.get('mismatch_type', '—'),
                        'server_end': entry.get('server_end', '—'),
                        'switch_end': entry.get('switch_end', '—'),
                    })

            if bay_entries:
                show_failure_report = True
                for entry in bay_entries:
                    error_type = entry.get('error_type', '')
                    if error_type == 'missing_nested_bay':
                        display_type = 'Missing NIC Port Bay'
                        bay_or_port = entry.get('cage', '—')
                    elif error_type == 'missing_switch_bay':
                        display_type = 'Missing Switch Port Bay'
                        bay_or_port = entry.get('port', '—')
                    else:
                        display_type = 'Unknown Bay Error'
                        bay_or_port = entry.get('port', entry.get('cage', '—'))
                    bay_error_rows.append({
                        'error_type_display': display_type,
                        'device': entry.get('device', '—'),
                        'bay_or_port': bay_or_port,
                        'hint': entry.get('hint', 'Run populate_transceiver_bays and regenerate.'),
                    })

        # BOM context injection (#382)
        from netbox_hedgehog.services.bom_export import get_plan_bom

        if not rack_pending and gs is not None and gs.status == choices.GenerationStatusChoices.GENERATED:
            plan_bom = get_plan_bom(instance)
        else:
            plan_bom = None

        # BOM comparison context injection (#401)
        from netbox_hedgehog.services.bom_comparison import compare_plan_vs_generated
        if not rack_pending and gs is not None and gs.status == choices.GenerationStatusChoices.GENERATED:
            plan_bom_comparison = compare_plan_vs_generated(instance)
        else:
            plan_bom_comparison = None

        # Display-only sync classification (#739); never affects actions.
        if (
            gs is not None
            and gs.status == choices.GenerationStatusChoices.GENERATED
        ):
            sync_display_state = gs.sync_display_state()
        else:
            sync_display_state = None

        # Server-Link Review + Switch-Fabric Link Review (#460)
        from netbox_hedgehog.services.connection_review import build_server_link_review
        from netbox_hedgehog.services.switch_fabric_review import build_switch_fabric_review
        server_link_review = build_server_link_review(instance)
        switch_fabric_review = build_switch_fabric_review(instance)

        # A visible allocation row does not grant access to the physical endpoints.
        locality_ranges = models.PlanLocalityRange.objects.none()
        if not rack_pending:
            locality_ranges = models.PlanLocalityRange.objects.restrict(request.user, 'view').filter(
                plan=instance,
                server_class__plan=instance,
                zone__switch_class__plan=instance,
                # Match #607's plan annotation too. It cannot establish ownership for writes.
                rack__custom_field_data__hedgehog_plan_id=str(instance.pk),
                switch__custom_field_data__hedgehog_plan_id=str(instance.pk),
                rack__in=Rack.objects.restrict(request.user, 'view'),
                switch__in=Device.objects.restrict(request.user, 'view'),
            ).select_related('server_class', 'rack', 'switch', 'zone')

        return {
            'server_classes': instance.server_classes.all(),
            'locality_ranges': locality_ranges,
            'switch_classes': instance.switch_classes.all(),
            'server_connections': server_connections,
            'can_generate_devices': can_generate_devices,
            'can_calculate_design': can_calculate_design,
            'can_export_native': can_calculate_design and server_count == 1 and bool(native_scopes(switch_classes)),
            'generation_busy': generation_busy,
            'is_first_time_generation': is_first_time,
            'is_destructive_regeneration': is_destructive,
            'expected_device_count': expected_device_count,
            'expected_interface_count': expected_interface_count,
            'expected_cable_count': expected_cable_count,
            'transceiver_bay_readiness': transceiver_bay_readiness,
            'show_failure_report': show_failure_report,
            'mismatch_rows': mismatch_rows,
            'bay_error_rows': bay_error_rows,
            'rack_pending': rack_pending,
            'rack_history_unverified': rack_pending == UNVERIFIED,
            'can_preview_racks': can_calculate_design and bool(rack_pending) and local_connections(instance).exists(),
            'plan_bom': plan_bom,
            'plan_bom_comparison': plan_bom_comparison,
            'sync_display_state': sync_display_state,
            'server_link_review': server_link_review,
            'switch_fabric_review': switch_fabric_review,
        }

    def _can_user_generate_devices(self, request, instance):
        """
        Check if user has all permissions required to generate devices.

        Requires:
        - Object-level change_topologyplan permission (supports ObjectPermission)
        - All DCIM permissions (add/delete device, add interface, add/delete cable)

        Args:
            request: HTTP request with user
            instance: TopologyPlan instance

        Returns:
            bool: True if user has all required permissions
        """
        # Required DCIM permissions
        required_perms = [
            'dcim.add_device',
            'dcim.delete_device',
            'dcim.add_interface',
            'dcim.add_cable',
            'dcim.delete_cable',
        ]

        # Check object-level change_topologyplan permission
        if not request.user.has_perm('netbox_hedgehog.change_topologyplan', instance):
            return False

        # Check all required DCIM permissions
        for perm in required_perms:
            if not request.user.has_perm(perm):
                return False

        return True


class TopologyPlanEditView(generic.ObjectEditView):
    """Create/Edit view for TopologyPlans"""
    queryset = models.TopologyPlan.objects.all()
    form = forms.TopologyPlanForm


class TopologyPlanDeleteView(generic.ObjectDeleteView):
    """Delete view for TopologyPlans"""
    queryset = models.TopologyPlan.objects.all()


def _rack_preview_history(plan, *, unverified):
    """Classify the previous result for display only. Queued rows also have timestamps."""
    if unverified:
        return 'unknown'
    state = getattr(plan, 'generation_state', None)
    if state is None:
        return 'empty'
    if (state.status == choices.GenerationStatusChoices.GENERATED
            and state.sync_display_state() in (SYNC_CHANGED, SYNC_IN_SYNC)):
        return 'pooled'
    return 'unknown'


def _rack_preview(request, plan, *, submitting=False):
    from ..services.rack_calculation import resolve_rack_plan
    from ..services.rack_preflight import inspect_destination

    try:
        TopologyPlanGenerateUpdateView._require_dcim_permissions(request, plan=plan)
    except PermissionDenied:
        if submitting:
            raise
        # Plan editors can inspect the design without observing DCIM.
        return {'resolution': resolve_rack_plan(plan), 'destination': None}
    resolution = resolve_rack_plan(plan)
    destination = None if resolution.errors else inspect_destination(plan, resolution)
    return {'resolution': resolution, 'destination': destination}


def _generation_refusal(request, plan):
    """Check after plan authorization, before recalculation, queuing or cleanup."""
    if has_saved_rack_evidence(plan):
        messages.error(request, UNVERIFIED)
        return redirect(plan.get_absolute_url())
    if local_connections(plan).exists():
        return _refuse_rack_generation(request, plan)
    return None


def _refuse_rack_generation(request, plan):
    # Never allow successful preflight alone to invoke the pooled generator.
    context = _rack_preview(request, plan, submitting=True)
    errors = context['resolution'].errors
    if errors:
        for issue in errors:
            messages.error(request, issue['error'])
    elif context['destination'] and context['destination'].problem:
        messages.error(request, context['destination'].problem)
    else:
        messages.error(request, RACK_PENDING)
    return redirect(plan.get_absolute_url())


class TopologyPlanGenerateView(PermissionRequiredMixin, View):
    """
    Preview and generate NetBox objects for a topology plan.

    GET: show preview counts and warnings
    POST: run generation via DeviceGenerator
    """
    permission_required = 'netbox_hedgehog.change_topologyplan'
    raise_exception = True
    template_name = 'netbox_hedgehog/topology_planning/topologyplan_generate.html'

    def get(self, request, pk):
        _require_topologyplan_change_permission(request)
        plan = get_object_or_404(models.TopologyPlan, pk=pk)
        _require_topologyplan_change_permission(request, plan)
        if local_connections(plan).exists():
            unverified = has_saved_rack_evidence(plan)
            return render(request, self.template_name, {
                'object': plan, 'rack_pending': UNVERIFIED if unverified else RACK_PENDING,
                'rack_preview_history': _rack_preview_history(plan, unverified=unverified),
                **_rack_preview(request, plan),
            })
        if has_saved_rack_evidence(plan):
            return HttpResponseBadRequest(UNVERIFIED)
        context = self._build_context(plan)
        return render(request, self.template_name, context)

    @transaction.atomic
    def post(self, request, pk):
        _require_topologyplan_change_permission(request)
        # Connection forms take this same lock. Keep the policy used for
        # placement and the snapshot written at the end in one transaction.
        plan = _lock_editable_plan(request, pk)
        refusal = _generation_refusal(request, plan)
        if refusal is not None:
            return refusal
        # DIET-607: rack-enabled generation requires rack DCIM permissions on
        # this (synchronous) path too — must not bypass rack RBAC.
        _require_rack_permissions(request, plan)
        if _generation_is_busy(plan):
            messages.error(
                request,
                "Cannot generate devices: generation is queued or in progress for this plan. "
                "Check the job status before trying again."
            )
            return redirect(plan.get_absolute_url())
        if plan.server_classes.count() == 0 or plan.switch_classes.count() == 0:
            messages.error(
                request,
                "Generation requires at least one server class and one switch class."
            )
            return redirect('plugins:netbox_hedgehog:topologyplan_generate', pk=plan.pk)

        readiness = check_transceiver_bay_readiness(plan)
        if not readiness.is_ready:
            logger.warning(
                'Generation blocked by transceiver pre-flight for plan %s (%s): %d blocker(s)',
                plan.pk, plan.name, len(readiness.missing),
            )
            messages.error(request, user_message(readiness))
            return redirect('plugins:netbox_hedgehog:topologyplan_generate', pk=plan.pk)

        try:
            # The constructor can create the default site and tag. Roll those
            # back too before converting a generation exception to a redirect.
            with transaction.atomic():
                generator = DeviceGenerator(plan=plan)
                result = generator.generate_all()
        except ValidationError as exc:
            messages.error(request, f"Generation failed: {' '.join(exc.messages)}")
            return redirect('plugins:netbox_hedgehog:topologyplan_generate', pk=plan.pk)
        except Exception as exc:  # pragma: no cover - safety net for UI feedback
            messages.error(request, f"Generation failed: {exc}")
            return redirect('plugins:netbox_hedgehog:topologyplan_generate', pk=plan.pk)

        # Re-fetch state to get the status the generator actually set (#345).
        plan.refresh_from_db()
        gs = plan.generation_state
        if gs.status == choices.GenerationStatusChoices.FAILED:
            report = gs.mismatch_report or {}
            if report.get('bay_errors'):
                detail = "Transceiver bays are missing. Run populate_transceiver_bays and regenerate."
            else:
                detail = "Transceiver compatibility mismatches found. See plan details for the mismatch report."
            messages.error(request, f"Generation failed: {detail}")
            return redirect('plugins:netbox_hedgehog:topologyplan_detail', pk=plan.pk)

        messages.success(
            request,
            "Generation complete: "
            f"{result.device_count} devices, "
            f"{result.interface_count} interfaces, "
            f"{result.cable_count} cables."
        )
        return redirect('plugins:netbox_hedgehog:topologyplan_detail', pk=plan.pk)

    def _build_context(self, plan):
        server_classes = plan.server_classes.prefetch_related('connections')
        switch_classes = plan.switch_classes.all()

        server_count = sum(sc.quantity for sc in server_classes)
        switch_count = sum(sc.effective_quantity for sc in switch_classes)
        port_count = sum(
            sc.quantity * connection.ports_per_connection
            for sc in server_classes
            for connection in sc.connections.all()
        )

        transceiver_bay_readiness = check_transceiver_bay_readiness(plan)

        return {
            'object': plan,
            'server_count': server_count,
            'switch_count': switch_count,
            'total_devices': server_count + switch_count,
            'interface_count': port_count * 2,
            'cable_count': port_count,
            'generation_state': getattr(plan, 'generation_state', None),
            'needs_regeneration': plan.needs_regeneration,
            'site_name': DeviceGenerator.DEFAULT_SITE_NAME,
            'transceiver_bay_readiness': transceiver_bay_readiness,
        }


class TopologyPlanGenerateUpdateView(View):
    """
    Unified generate/update action for TopologyPlans (DIET #127).

    Single endpoint that:
    1. Auto-recalculates switch quantities before generation
    2. Generates/regenerates NetBox objects via DeviceGenerator
    3. Creates/updates GenerationState with comprehensive snapshot

    Originally replaced the dual "Generate" + "Recalculate" buttons (#127). A
    separate, clearly labelled "Calculate design" action (#727, served by
    TopologyPlanRecalculateView) now exists for calculation-only use; this
    view remains the only generation path.

    POST: Generate or update devices based on current plan state

    Note: Permission checks are done manually inside post() to support
    both model-level and object-level (ObjectPermission) permissions.
    """

    # Required DCIM permissions for device/cable generation
    REQUIRED_DCIM_PERMISSIONS = [
        'dcim.add_device',
        'dcim.delete_device',
        'dcim.add_interface',
        'dcim.add_cable',
        'dcim.delete_cable',
    ]

    @transaction.atomic
    def post(self, request, pk):
        """
        Handle unified generate/update POST request.

        Workflow:
        1. Check permissions (change_topologyplan + 6 DCIM perms)
        2. Validate plan has server + switch classes
        3. Auto-recalculate switch quantities
        4. Generate/regenerate devices via DeviceGenerator
        5. Redirect to detail page with success/error message

        Args:
            request: HTTP request
            pk: TopologyPlan primary key

        Returns:
            HttpResponse redirect to detail page
        """
        # NetBox dispatches on commit, after the job link has also been saved.
        plan = _lock_editable_plan(request, pk)
        refusal = _generation_refusal(request, plan)
        if refusal is not None:
            return refusal

        # Pre-flight: check transceiver bay readiness before enforcing DCIM perms
        # so the error is visible to plan editors even without device-creation perms.
        readiness = check_transceiver_bay_readiness(plan)
        if not readiness.is_ready:
            logger.warning(
                'Generation blocked by transceiver pre-flight for plan %s (%s): %d blocker(s)',
                plan.pk, plan.name, len(readiness.missing),
            )
            messages.error(request, user_message(readiness))
            return redirect('plugins:netbox_hedgehog:topologyplan_detail', pk=plan.pk)

        # Enforce DCIM permissions (required for device/cable generation)
        self._require_dcim_permissions(request, plan=plan)

        # Validate plan has required classes
        if plan.server_classes.count() == 0:
            messages.error(
                request,
                "Cannot generate devices: plan requires at least one server class."
            )
            return redirect('plugins:netbox_hedgehog:topologyplan_detail', pk=plan.pk)

        if plan.switch_classes.count() == 0:
            messages.error(
                request,
                "Cannot generate devices: plan requires at least one switch class."
            )
            return redirect('plugins:netbox_hedgehog:topologyplan_detail', pk=plan.pk)

        # Step 1: Check if plan is already locked (QUEUED or IN_PROGRESS)
        if hasattr(plan, 'generation_state'):
            status = plan.generation_state.status
            job = plan.generation_state.job

            # Allow re-enqueue if job was deleted (orphaned state)
            if status in [choices.GenerationStatusChoices.QUEUED, choices.GenerationStatusChoices.IN_PROGRESS] and job is not None:
                status_label = "queued" if status == choices.GenerationStatusChoices.QUEUED else "in progress"
                messages.error(
                    request,
                    f"Cannot start generation: a job is already {status_label} for this plan. "
                    "Wait for the current job to complete before starting a new one."
                )
                return redirect('plugins:netbox_hedgehog:topologyplan_detail', pk=plan.pk)

            # If job is None but status is QUEUED/IN_PROGRESS, reset to FAILED
            # This handles the orphaned job scenario (user deleted job from Jobs page)
            if status in [choices.GenerationStatusChoices.QUEUED, choices.GenerationStatusChoices.IN_PROGRESS] and job is None:
                plan.generation_state.status = choices.GenerationStatusChoices.FAILED
                plan.generation_state.save()
                messages.warning(
                    request,
                    "Previous job was deleted. Resetting generation state to allow new generation."
                )

        # Step 2: Auto-recalculate switch quantities (fail-fast on calc errors)
        calc_result = update_plan_calculations(plan)
        if calc_result['errors']:
            # Show first calculation error and abort
            first_error = calc_result['errors'][0]
            switch_class_id = (
                first_error.get('switch_class_id')
                or first_error.get('switch_class')
                or 'unknown'
            )
            message = first_error.get('message') or first_error.get('error') or 'Unknown error'
            messages.error(
                request,
                f"Cannot generate devices due to calculation errors: "
                f"{switch_class_id}: {message}"
            )
            return redirect('plugins:netbox_hedgehog:topologyplan_detail', pk=plan.pk)

        # Step 3: Enqueue background job for device generation
        # Create/update GenerationState with QUEUED status
        state, created = models.GenerationState.objects.update_or_create(
            plan=plan,
            defaults={
                'status': choices.GenerationStatusChoices.QUEUED,
                'device_count': 0,
                'interface_count': 0,
                'cable_count': 0,
                'snapshot': {},
            }
        )

        # Get timeout from plugin config (default: 3600 seconds = 1 hour)
        plugin_config = settings.PLUGINS_CONFIG.get('netbox_hedgehog', {})
        timeout = plugin_config.get('device_generation_timeout', 3600)

        # Enqueue DeviceGenerationJob (passing plan_id as arg, not instance).
        # TopologyPlan is not a NetBox job-capable object type, so the
        # GenerationState relation is the authoritative plan-to-job link.
        job = DeviceGenerationJob.enqueue(
            name=f"Generate devices for plan: {plan.name}",
            user=request.user,
            plan_id=plan.pk,
            timeout=timeout,
        )

        # Link job to GenerationState
        state.job = job
        state.save()

        # Redirect to NetBox Job detail page
        return redirect(job.get_absolute_url())

    @classmethod
    def _require_dcim_permissions(cls, request, plan=None):
        """
        Enforce DCIM permissions required for device/cable generation.

        DIET-607: a plan with any rack-enabled server class additionally requires
        dcim.add_rack / dcim.delete_rack (generation creates/deletes real racks).
        Plans without rack placement are unaffected.

        Raises:
            PermissionDenied: If user lacks any required DCIM permission
        """
        for perm in cls.REQUIRED_DCIM_PERMISSIONS:
            if not request.user.has_perm(perm):
                raise PermissionDenied(
                    f"Device generation requires '{perm}' permission. "
                    f"Contact administrator for device management permissions."
                )
        # DIET-607: rack DCIM permissions (shared with the sync path).
        if plan is not None:
            _require_rack_permissions(request, plan)


class TopologyPlanRecalculateView(PermissionRequiredMixin, View):
    """
    Recalculate action for TopologyPlans.

    Triggers calculation engine to update all switch quantities
    based on current server quantities and connection requirements.
    """
    permission_required = 'netbox_hedgehog.change_topologyplan'
    raise_exception = True

    @transaction.atomic
    def post(self, request, pk):
        """Handle recalculate POST request ("Calculate design" action).

        Updates saved calculated switch quantities only. It never creates,
        updates or deletes NetBox inventory or GenerationState.
        """
        _require_topologyplan_change_permission(request)
        plan = _lock_editable_plan(request, pk)

        # A competing admission must finish linking its job before this check.
        if _generation_is_busy(plan):
            messages.error(
                request,
                "Cannot calculate design: a generation job is queued or in progress "
                "for this plan. Wait for it to finish, then try again."
            )
            return redirect('plugins:netbox_hedgehog:topologyplan_detail', pk=pk)

        # Run calculation engine
        result = update_plan_calculations(plan)
        calculated = len(result['summary'])
        failed = len(result['errors'])

        if calculated and not failed:
            messages.success(
                request,
                f"Recalculated {calculated} switch classes for plan '{plan.name}'. "
                "Saved design quantities only; NetBox inventory was not changed."
            )
        elif calculated and failed:
            messages.warning(
                request,
                f"Partially calculated plan '{plan.name}': {calculated} switch classes "
                f"updated, {failed} failed (see errors below). "
                "NetBox inventory was not changed."
            )
        elif not failed:
            messages.info(
                request,
                f"Nothing to calculate for plan '{plan.name}': no switch classes use "
                "calculated quantities (for example, only mesh classes with manual "
                "quantities). No quantities were changed and NetBox inventory was not changed."
            )

        # Show error messages for any validation errors
        for error_info in result['errors']:
            messages.error(
                request,
                f"Error calculating '{error_info['switch_class']}': {error_info['error']}"
            )

        # Redirect back to plan detail page
        return redirect('plugins:netbox_hedgehog:topologyplan_detail', pk=pk)


class TopologyPlanExportView(PermissionRequiredMixin, View):
    """
    Export action for TopologyPlans (DIET-139).

    Generates Hedgehog wiring diagram YAML from a topology plan's NetBox inventory
    (Devices, Interfaces, Cables created by device generation).

    IMPORTANT: Export is inventory-based and read-only.
    - Requires device generation to be completed before export
    - Does NOT mutate the plan (removed update_plan_calculations call)
    - Reads actual NetBox Interface names for port naming (including breakout suffixes)

    Requires change_topologyplan permission for historical reasons (permission model unchanged).
    """
    permission_required = 'netbox_hedgehog.change_topologyplan'
    raise_exception = True

    @staticmethod
    def _export_filename_base(plan):
        filename = re.sub(r'[^a-z0-9-]', '-', plan.name.lower())
        filename = re.sub(r'-+', '-', filename)
        return filename.strip('-') or f'plan-{plan.pk}'

    def get(self, request, pk):
        """Handle export GET request with precondition validation (DIET-139)"""
        _require_topologyplan_change_permission(request)
        plan = get_object_or_404(models.TopologyPlan, pk=pk)
        _require_topologyplan_change_permission(request, plan)

        reason = pooled_blocker(plan)
        if reason:
            return HttpResponseBadRequest(reason)
        # ===== PRECONDITION VALIDATION (DIET-139) =====
        # Export requires device generation to be completed

        # Check 1: Generation state must exist
        try:
            generation_state = plan.generation_state
        except AttributeError:
            return HttpResponseBadRequest(
                "Device generation has not been run for this plan. "
                "Click 'Generate Devices' to create NetBox inventory first."
            )

        # Check 2: Generation status must be GENERATED
        if generation_state.status != choices.GenerationStatusChoices.GENERATED:
            return HttpResponseBadRequest(
                f"Device generation status is '{generation_state.status}'. "
                f"Complete device generation before exporting YAML."
            )

        # Check 3: Devices must exist in NetBox
        device_count = Device.objects.filter(
            custom_field_data__hedgehog_plan_id=str(plan.pk)
        ).count()
        if device_count == 0:
            return HttpResponseBadRequest(
                "No devices found in NetBox inventory for this plan. "
                "Device generation may have failed or devices were deleted."
            )

        # Check 4: Cables must exist in NetBox
        cable_count = Cable.objects.filter(
            custom_field_data__hedgehog_plan_id=str(plan.pk)
        ).count()
        if cable_count == 0:
            return HttpResponseBadRequest(
                "No cables found in NetBox inventory for this plan. "
                "Device generation may have failed or is incomplete."
            )

        # ===== GENERATE YAML FROM INVENTORY (DIET-139) =====
        # Do NOT call update_plan_calculations - export is read-only.
        # Multi-fabric managed plans should download one artifact per fabric.
        try:
            generator = YAMLGenerator(plan)
            managed_fabrics = (
                generator._managed_fabric_names_from_inventory()
                or generator._managed_fabric_names_from_plan()
            )
            filename_base = self._export_filename_base(plan)

            if len(managed_fabrics) > 1:
                archive_buffer = io.BytesIO()
                with zipfile.ZipFile(archive_buffer, mode='w', compression=zipfile.ZIP_DEFLATED) as archive:
                    for fabric in managed_fabrics:
                        yaml_content = generate_yaml_for_plan(plan, fabric=fabric)
                        archive.writestr(f"{filename_base}-{fabric}.yaml", yaml_content)

                response = HttpResponse(
                    archive_buffer.getvalue(),
                    content_type='application/zip',
                )
                response['Content-Disposition'] = (
                    f'attachment; filename="{filename_base}-by-fabric.zip"'
                )
                return response

            if len(managed_fabrics) == 1:
                fabric = managed_fabrics[0]
                # A single downloaded artifact represents the complete plan.  Keep
                # this call unscoped so standalone unmanaged devices are emitted as
                # Server CRD surrogates.  A fabric-scoped generator intentionally
                # includes only surrogates cabled to that fabric, which is correct
                # for the per-fabric members of a multi-fabric ZIP but would drop
                # valid OOB inventory from a single-artifact export.
                yaml_content = generate_yaml_for_plan(plan)
                filename = f"{filename_base}-{fabric}.yaml"
            else:
                yaml_content = generate_yaml_for_plan(plan)
                filename = f"{filename_base}.yaml"
        except Exception as e:
            return HttpResponseBadRequest(
                f"YAML generation failed: {str(e)}"
            )

        response = HttpResponse(yaml_content, content_type='text/yaml; charset=utf-8')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response


class NativeWiringExportView(PermissionRequiredMixin, View):
    """One explicit, read-only download. Keep deployment context out of URLs and storage."""

    permission_required = 'netbox_hedgehog.change_topologyplan'
    raise_exception = True
    template_name = 'netbox_hedgehog/topology_planning/native_export.html'

    def get(self, request, pk):
        return self._export(request, pk, None)

    def post(self, request, pk):
        return self._export(request, pk, request.POST)

    def _export(self, request, pk, data):
        plan = get_object_or_404(models.TopologyPlan, pk=pk)
        _require_topologyplan_change_permission(request, plan)
        try:
            generation = current_generation(plan)
            scopes = native_scopes(plan.switch_classes.all())
            if not scopes:
                raise ValidationError(SHAPE)
        except ValidationError as exc:
            return render(request, self.template_name, {
                'plan': plan, 'problem': ' '.join(exc.messages),
            }, status=400)

        form = NativeExportForm(data, scopes=scopes, generation=generation)
        if form.is_valid():
            try:
                wiring = native_wiring(plan, form.cleaned_data)
            except ValidationError as exc:
                form.add_error(None, ' '.join(exc.messages))
            except ValueError:
                form.add_error(None, 'Cannot export this inventory. Check the existing Export YAML result.')
            else:
                filename = TopologyPlanExportView._export_filename_base(plan)
                response = HttpResponse(wiring, content_type='text/yaml; charset=utf-8')
                response['Content-Disposition'] = f'attachment; filename="{filename}-native.yaml"'
                response['Cache-Control'] = 'private, no-store'
                return response
        return render(request, self.template_name, {'plan': plan, 'form': form},
                      status=400 if form.is_bound else 200)


class TopologyPlanBOMCSVView(LoginRequiredMixin, View):
    """
    Download BOM as CSV for a topology plan (#382).

    Read-only. Enforces object-level view_topologyplan permission on the
    specific TopologyPlan via NetBox's ObjectPermissionBackend.
    Only available when GenerationState.status == GENERATED.
    """
    raise_exception = True

    def get(self, request, pk):
        from netbox_hedgehog.services.bom_export import get_plan_bom, render_bom_csv

        plan = get_object_or_404(models.TopologyPlan, pk=pk)
        if not request.user.has_perm('netbox_hedgehog.view_topologyplan', plan):
            raise PermissionDenied
        reason = pooled_blocker(plan)
        if reason:
            return HttpResponseBadRequest(reason)
        gs = getattr(plan, 'generation_state', None)

        if gs is None:
            return HttpResponseBadRequest(
                "Device generation has not been completed for this plan."
            )
        if gs.status != choices.GenerationStatusChoices.GENERATED:
            return HttpResponseBadRequest(
                f"BOM download is only available when generation status is 'generated'. "
                f"Current status: '{gs.status}'."
            )

        bom = get_plan_bom(plan)
        content = render_bom_csv(bom)
        response = HttpResponse(content, content_type='text/csv; charset=utf-8')
        response['Content-Disposition'] = f'attachment; filename="plan-{plan.pk}-bom.csv"'
        return response


class TopologyPlanBOMPerDeviceCSVView(LoginRequiredMixin, View):
    """
    Download per-device BOM as CSV for a topology plan (#389).

    Read-only. Enforces object-level view_topologyplan permission.
    Only available when GenerationState.status == GENERATED.
    """
    raise_exception = True

    def get(self, request, pk):
        from netbox_hedgehog.services.bom_export import (
            get_plan_bom_by_device, render_bom_per_device_csv,
        )

        plan = get_object_or_404(models.TopologyPlan, pk=pk)
        if not request.user.has_perm('netbox_hedgehog.view_topologyplan', plan):
            raise PermissionDenied
        reason = pooled_blocker(plan)
        if reason:
            return HttpResponseBadRequest(reason)
        gs = getattr(plan, 'generation_state', None)
        if gs is None:
            return HttpResponseBadRequest(
                "Device generation has not been completed for this plan."
            )
        if gs.status != choices.GenerationStatusChoices.GENERATED:
            return HttpResponseBadRequest(
                f"BOM download is only available when generation status is 'generated'. "
                f"Current status: '{gs.status}'."
            )

        bom = get_plan_bom_by_device(plan)
        content = render_bom_per_device_csv(bom)
        response = HttpResponse(content, content_type='text/csv; charset=utf-8')
        response['Content-Disposition'] = f'attachment; filename="plan-{plan.pk}-bom-per-device.csv"'
        return response


class TopologyPlanBOMComparisonCSVView(LoginRequiredMixin, View):
    """
    Download planned-vs-generated BOM comparison as CSV for a topology plan (#401).

    Read-only. Enforces object-level view_topologyplan permission.
    Only available when GenerationState.status == GENERATED.
    """
    raise_exception = True

    def get(self, request, pk):
        from netbox_hedgehog.services.bom_comparison import (
            compare_plan_vs_generated, render_comparison_csv,
        )

        plan = get_object_or_404(models.TopologyPlan, pk=pk)
        if not request.user.has_perm('netbox_hedgehog.view_topologyplan', plan):
            raise PermissionDenied
        reason = pooled_blocker(plan)
        if reason:
            return HttpResponseBadRequest(reason)
        gs = getattr(plan, 'generation_state', None)
        if gs is None:
            return HttpResponseBadRequest(
                "Device generation has not been completed for this plan."
            )
        if gs.status != choices.GenerationStatusChoices.GENERATED:
            return HttpResponseBadRequest(
                f"BOM comparison is only available when generation status is 'generated'. "
                f"Current status: '{gs.status}'."
            )

        result = compare_plan_vs_generated(plan)
        content = render_comparison_csv(result)
        response = HttpResponse(content, content_type='text/csv; charset=utf-8')
        response['Content-Disposition'] = (
            f'attachment; filename="plan-{plan.pk}-bom-comparison.csv"'
        )
        return response


# =============================================================================
# PlanServerClass Views (DIET-004)
# =============================================================================

class PlanServerClassListView(generic.ObjectListView):
    """List view for PlanServerClasses"""
    queryset = models.PlanServerClass.objects.all()
    table = tables.PlanServerClassTable


class PlanLocalityRangeListView(generic.ObjectListView):
    """Read-only list view for the persisted rack-locality report (DIET-607)."""
    queryset = models.PlanLocalityRange.objects.all()
    table = tables.PlanLocalityRangeTable
    actions = {}  # read-only artifact: no add/import/export bulk actions


class PlanServerClassView(generic.ObjectView):
    """Detail view for a single PlanServerClass"""
    queryset = models.PlanServerClass.objects.all()
    template_name = 'netbox_hedgehog/planserverclass.html'


class PlanServerClassEditView(generic.ObjectEditView):
    """Create/Edit view for PlanServerClasses"""
    queryset = models.PlanServerClass.objects.all()
    form = forms.PlanServerClassForm

    def dispatch(self, request, *args, **kwargs):
        """Check if plan is locked before allowing edit or create"""
        from netbox_hedgehog.models import TopologyPlan

        plan = None

        # For edit, get plan from existing object
        if kwargs.get('pk'):
            obj = get_object_or_404(self.queryset, pk=kwargs['pk'])
            plan = obj.plan
        # For create, get plan from query param or POST data
        else:
            plan_id = request.GET.get('plan') or request.POST.get('plan')
            if plan_id:
                try:
                    plan = TopologyPlan.objects.get(pk=plan_id)
                except TopologyPlan.DoesNotExist:
                    pass  # Let form validation handle invalid plan

        # Check if plan is locked
        if plan and self._is_plan_locked(plan, request):
            return redirect('plugins:netbox_hedgehog:topologyplan_detail', pk=plan.pk)

        return super().dispatch(request, *args, **kwargs)

    def _is_plan_locked(self, plan, request):
        """Check if plan is locked during generation"""
        if hasattr(plan, 'generation_state'):
            if plan.generation_state.status in [choices.GenerationStatusChoices.QUEUED, choices.GenerationStatusChoices.IN_PROGRESS]:
                messages.error(
                    request,
                    "Cannot modify plan during device generation. Wait for job to complete."
                )
                return True
        return False


class PlanServerClassDeleteView(generic.ObjectDeleteView):
    """Delete view for PlanServerClasses"""
    queryset = models.PlanServerClass.objects.all()

    def dispatch(self, request, *args, **kwargs):
        """Check if plan is locked before allowing delete"""
        obj = get_object_or_404(self.queryset, pk=kwargs['pk'])
        if hasattr(obj.plan, 'generation_state'):
            if obj.plan.generation_state.status in [choices.GenerationStatusChoices.QUEUED, choices.GenerationStatusChoices.IN_PROGRESS]:
                messages.error(
                    request,
                    "Cannot modify plan during device generation. Wait for job to complete."
                )
                return redirect('plugins:netbox_hedgehog:topologyplan_detail', pk=obj.plan.pk)
        return super().dispatch(request, *args, **kwargs)


# =============================================================================
# PlanSwitchClass Views (DIET-004)
# =============================================================================

class PlanSwitchClassListView(generic.ObjectListView):
    """List view for PlanSwitchClasses"""
    queryset = models.PlanSwitchClass.objects.all()
    table = tables.PlanSwitchClassTable


class PlanSwitchClassView(generic.ObjectView):
    """Detail view for a single PlanSwitchClass"""
    queryset = models.PlanSwitchClass.objects.all()
    template_name = 'netbox_hedgehog/planswitchclass.html'


class PlanSwitchClassEditView(generic.ObjectEditView):
    """Create/Edit view for PlanSwitchClasses"""
    queryset = models.PlanSwitchClass.objects.all()
    form = forms.PlanSwitchClassForm

    def dispatch(self, request, *args, **kwargs):
        """Check if plan is locked before allowing edit or create"""
        from netbox_hedgehog.models import TopologyPlan

        plan = None

        # For edit, get plan from existing object
        if kwargs.get('pk'):
            obj = get_object_or_404(self.queryset, pk=kwargs['pk'])
            plan = obj.plan
        # For create, get plan from query param or POST data
        else:
            plan_id = request.GET.get('plan') or request.POST.get('plan')
            if plan_id:
                try:
                    plan = TopologyPlan.objects.get(pk=plan_id)
                except TopologyPlan.DoesNotExist:
                    pass  # Let form validation handle invalid plan

        # Check if plan is locked
        if plan and hasattr(plan, 'generation_state'):
            if plan.generation_state.status in [choices.GenerationStatusChoices.QUEUED, choices.GenerationStatusChoices.IN_PROGRESS]:
                messages.error(
                    request,
                    "Cannot modify plan during device generation. Wait for job to complete."
                )
                return redirect('plugins:netbox_hedgehog:topologyplan_detail', pk=plan.pk)

        return super().dispatch(request, *args, **kwargs)


class PlanSwitchClassDeleteView(generic.ObjectDeleteView):
    """Delete view for PlanSwitchClasses"""
    queryset = models.PlanSwitchClass.objects.all()

    def dispatch(self, request, *args, **kwargs):
        """Check if plan is locked before allowing delete"""
        obj = get_object_or_404(self.queryset, pk=kwargs['pk'])
        if hasattr(obj.plan, 'generation_state'):
            if obj.plan.generation_state.status in [choices.GenerationStatusChoices.QUEUED, choices.GenerationStatusChoices.IN_PROGRESS]:
                messages.error(
                    request,
                    "Cannot modify plan during device generation. Wait for job to complete."
                )
                return redirect('plugins:netbox_hedgehog:topologyplan_detail', pk=obj.plan.pk)
        return super().dispatch(request, *args, **kwargs)


# =============================================================================
# PlanServerConnection Views (DIET-005)
# =============================================================================

# =============================================================================
# PlanServerNIC Views (DIET-294)
# =============================================================================

class PlanServerNICListView(generic.ObjectListView):
    """List view for PlanServerNICs."""
    queryset = models.PlanServerNIC.objects.select_related('server_class', 'module_type')
    table = tables.PlanServerNICTable


class PlanServerNICView(generic.ObjectView):
    """Detail view for a single PlanServerNIC."""
    queryset = models.PlanServerNIC.objects.select_related('server_class', 'module_type')
    template_name = 'netbox_hedgehog/topology_planning/planservernic.html'


class PlanServerNICEditView(generic.ObjectEditView):
    """Create/Edit view for PlanServerNICs."""
    queryset = models.PlanServerNIC.objects.all()
    form = forms.PlanServerNICForm


class PlanServerNICDeleteView(generic.ObjectDeleteView):
    """Delete view for PlanServerNICs."""
    queryset = models.PlanServerNIC.objects.all()


# =============================================================================
# PlanServerConnection Views (DIET-005)
# =============================================================================

class PlanServerConnectionListView(generic.ObjectListView):
    """List view for PlanServerConnections"""
    queryset = models.PlanServerConnection.objects.select_related(
        'server_class',
        'server_class__plan',
        'target_zone',
        'target_zone__switch_class',
        'target_zone__switch_class__plan',
    )
    table = tables.PlanServerConnectionTable


class PlanServerConnectionView(generic.ObjectView):
    """Detail view for a single PlanServerConnection"""
    queryset = models.PlanServerConnection.objects.select_related(
        'server_class',
        'server_class__plan',
        'target_zone',
        'target_zone__switch_class',
        'target_zone__switch_class__plan',
        'nic',
        'nic__module_type',
    )


class _ConnectionPlanGuard:
    """Order connection writes with Calculate and Generate/Update on this plan."""

    # NetBox dispatch checks permissions and restricts self.queryset before
    # these handlers. Do not expose a busy redirect ahead of that check.
    def get(self, request, *args, **kwargs):
        refusal = self._busy_redirect(request, kwargs.get('pk'), lock=False)
        if refusal is not None:
            return refusal
        return super().get(request, *args, **kwargs)

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        refusal = self._busy_redirect(request, kwargs.get('pk'), lock=True)
        if refusal is not None:
            return refusal
        return super().post(request, *args, **kwargs)

    def _busy_redirect(self, request, pk, *, lock):
        # Resolve only the owner ID here. The generic view loads the actual
        # connection and validates the submitted scope after any lock wait.
        if pk is not None:
            owner = self.queryset.values_list('server_class__plan_id', flat=True)
            plan_id = get_object_or_404(owner, pk=pk)
        elif lock:
            field = 'quickadd-server_class' if request.GET.get('_quickadd') else 'server_class'
            server_id = request.POST.get(field)
            try:
                plan_id = models.PlanServerClass.objects.values_list('plan_id', flat=True).get(pk=server_id)
            except (models.PlanServerClass.DoesNotExist, ValueError):
                # Leave missing or malformed selections to the form.
                return None
        else:
            return None

        plans = models.TopologyPlan.objects
        plan = get_object_or_404(plans.select_for_update() if lock else plans.all(), pk=plan_id)
        if _generation_is_busy(plan):
            messages.error(request, "Cannot modify plan during device generation. Wait for job to complete.")
            return redirect(plan.get_absolute_url())
        return None


class PlanServerConnectionEditView(_ConnectionPlanGuard, generic.ObjectEditView):
    """Create/Edit view for PlanServerConnections"""
    queryset = models.PlanServerConnection.objects.all()
    form = forms.PlanServerConnectionForm


class PlanServerConnectionDeleteView(_ConnectionPlanGuard, generic.ObjectDeleteView):
    """Delete view for PlanServerConnections"""
    queryset = models.PlanServerConnection.objects.all()


# =============================================================================
# SwitchPortZone Views (DIET-011)
# =============================================================================

def _safe_internal_return_url(request, raw):
    """Return ``raw`` only if it is a same-site relative path, else None (#729)."""
    from urllib.parse import urlsplit
    from django.utils.http import url_has_allowed_host_and_scheme

    if not raw or not isinstance(raw, str) or len(raw) > 2000:
        return None
    if not raw.startswith('/') or raw.startswith('//') or '\\' in raw:
        return None
    if any(ord(c) < 32 for c in raw):
        return None
    parts = urlsplit(raw)
    if parts.scheme or parts.netloc:
        return None
    if not url_has_allowed_host_and_scheme(raw, allowed_hosts={request.get_host()}):
        return None
    return raw


class SwitchPortZoneListView(generic.ObjectListView):
    """
    List view for SwitchPortZones (#729).

    Zones are plan-scoped, so the list shows nothing until a topology plan (or
    the explicit "All plans" option) is chosen via GET. No plan is remembered or
    guessed. The user's restricted querysets bound choices and rows; the filter
    is navigation, not authorization.
    """
    queryset = models.SwitchPortZone.objects.select_related(
        'switch_class',
        'switch_class__plan',
        'breakout_option',
    )
    table = tables.SwitchPortZoneTable
    template_name = 'netbox_hedgehog/topology_planning/switchportzone_list.html'
    # NetBox 4.4's header Add button ignores ObjectAction.url_params and would
    # lose plan/return context, so drop it; the template renders a scoped Add.
    actions = tuple(
        a for a in generic.ObjectListView.actions if getattr(a, '__name__', '') != 'AddObject'
    )

    def get(self, request, *args, **kwargs):
        from urllib.parse import urlencode
        from django.urls import reverse
        from ..forms.topology_planning import SwitchPortZoneFilterForm

        form = SwitchPortZoneFilterForm(request.GET or None, user=request.user)
        ctx = {
            'zone_filter_form': form,
            'zone_state': 'unselected',
            'zone_plan': None,
            'zone_switch_class': None,
            'zone_q': '',
            'zone_scope_has_zones': False,
            'zone_add_url': None,
            'zone_can_add': request.user.has_perm('netbox_hedgehog.add_switchportzone'),
        }
        # Rows are the intersection of visible zones, switch classes and parent plans.
        qs = self.queryset.restrict(request.user, 'view').filter(
            switch_class__in=models.PlanSwitchClass.objects.restrict(request.user, 'view'),
            switch_class__plan__in=models.TopologyPlan.objects.restrict(request.user, 'view'),
        )

        if form.is_bound and not form.is_valid():
            ctx['zone_state'] = 'invalid'
            qs = qs.none()
        elif not form.is_bound or not form.cleaned_data.get('plan'):
            qs = qs.none()
        else:
            data = form.cleaned_data
            plan = form.get_plan()
            switch_class = data.get('switch_class')
            if plan is not None:
                qs = qs.filter(switch_class__plan_id=plan.pk)
            if switch_class is not None:
                qs = qs.filter(switch_class_id=switch_class.pk)
            ctx['zone_state'] = 'plan' if plan is not None else 'all'
            ctx['zone_plan'] = plan
            ctx['zone_switch_class'] = switch_class
            ctx['zone_scope_has_zones'] = qs.exists()
            q = (data.get('q') or '').strip()
            ctx['zone_q'] = q
            if q:
                qs = qs.filter(zone_name__icontains=q)
            add_params = {'return_url': request.get_full_path()}
            if plan is not None:
                add_params['plan'] = plan.pk
            if switch_class is not None:
                add_params['switch_class'] = switch_class.pk
            ctx['zone_add_url'] = (
                reverse('plugins:netbox_hedgehog:switchportzone_add') + '?' + urlencode(add_params)
            )

        self.queryset = qs
        self._zone_ctx = ctx
        return super().get(request, *args, **kwargs)

    def get_extra_context(self, request, *args, **kwargs):
        context = super().get_extra_context(request, *args, **kwargs) or {}
        context.update(getattr(self, '_zone_ctx', {}))
        return context


class SwitchPortZoneView(generic.ObjectView):
    """Detail view for a single SwitchPortZone"""
    queryset = models.SwitchPortZone.objects.select_related(
        'switch_class',
        'switch_class__plan',
        'breakout_option',
    )
    template_name = 'netbox_hedgehog/topology_planning/switchportzone.html'


class SwitchPortZoneEditView(generic.ObjectEditView):
    """Create/Edit view for SwitchPortZones"""
    queryset = models.SwitchPortZone.objects.all()
    form = forms.SwitchPortZoneForm
    template_name = 'netbox_hedgehog/topology_planning/switchportzone_edit.html'

    def dispatch(self, request, *args, **kwargs):
        # Per-request scoped form: limits Switch Class choices on add (#729).
        if kwargs.get('pk'):
            plan_id = switch_class_id = None
        else:
            plan_id = request.GET.get('plan')
            switch_class_id = request.GET.get('switch_class')
        self.form = forms.SwitchPortZoneForm.scoped(request.user, plan_id, switch_class_id)
        return super().dispatch(request, *args, **kwargs)

    def get_return_url(self, request, obj=None):
        """Honor only a validated same-site return_url; never an external one."""
        safe = _safe_internal_return_url(
            request, request.POST.get('return_url') or request.GET.get('return_url')
        )
        if safe:
            return safe
        if obj is not None and getattr(obj, 'pk', None):
            return obj.get_absolute_url()
        from django.urls import reverse
        return reverse('plugins:netbox_hedgehog:switchportzone_list')


class SwitchPortZoneDeleteView(generic.ObjectDeleteView):
    """Delete view for SwitchPortZones"""
    queryset = models.SwitchPortZone.objects.all()
    template_name = 'netbox_hedgehog/topology_planning/switchportzone_delete.html'
