from django.urls import path, reverse_lazy
from django.views.generic import TemplateView, ListView, CreateView, UpdateView, DeleteView, RedirectView
from netbox.views.generic import ObjectView
from utilities.views import ObjectPermissionRequiredMixin

from .models import HedgehogFabric, VPC, External
from .forms import HedgehogFabricForm, VPCForm, ExternalForm
from .simple_sync import SimpleFabricSyncView, SimpleFabricTestConnectionView
# Import VPC API views
from .views.vpc_api import (
    VPCListView, VPCView, VPCEditView, VPCDeleteView,
    ExternalListView, ExternalView, ExternalEditView, ExternalDeleteView,
    IPv4NamespaceListView, IPv4NamespaceView, IPv4NamespaceEditView, IPv4NamespaceDeleteView,
    ExternalAttachmentListView, ExternalAttachmentView, ExternalAttachmentEditView, ExternalAttachmentDeleteView,
    ExternalPeeringListView, ExternalPeeringView, ExternalPeeringEditView, ExternalPeeringDeleteView,
    VPCAttachmentListView, VPCAttachmentView, VPCAttachmentEditView, VPCAttachmentDeleteView,
    VPCPeeringListView, VPCPeeringView, VPCPeeringEditView, VPCPeeringDeleteView
)
# Import Wiring API views
from .views.wiring_api import (
    ConnectionListView, ConnectionView, ConnectionEditView, ConnectionDeleteView,
    SwitchListView, SwitchView, SwitchEditView, SwitchDeleteView,
    ServerListView, ServerView, ServerEditView, ServerDeleteView,
    SwitchGroupListView, SwitchGroupView, SwitchGroupEditView, SwitchGroupDeleteView,
    VLANNamespaceListView, VLANNamespaceView, VLANNamespaceEditView, VLANNamespaceDeleteView
)
# Import Topology Planning views (DIET)
from .views.topology_planning import (
    BreakoutOptionListView, BreakoutOptionView, BreakoutOptionEditView, BreakoutOptionDeleteView,
    DeviceTypeExtensionListView, DeviceTypeExtensionView, DeviceTypeExtensionEditView, DeviceTypeExtensionDeleteView,
    TopologyPlanListView, TopologyPlanView, TopologyPlanEditView, TopologyPlanDeleteView,
    TopologyPlanGenerateView, TopologyPlanGenerateUpdateView, TopologyPlanRecalculateView, TopologyPlanExportView,
    NativeWiringExportView,
    TopologyPlanBOMCSVView, TopologyPlanBOMPerDeviceCSVView, TopologyPlanBOMComparisonCSVView,
    PlanServerClassListView, PlanServerClassView, PlanServerClassEditView, PlanServerClassDeleteView,
    PlanLocalityRangeListView,
    PlanSwitchClassListView, PlanSwitchClassView, PlanSwitchClassEditView, PlanSwitchClassDeleteView,
    PlanServerNICListView, PlanServerNICView, PlanServerNICEditView, PlanServerNICDeleteView,
    PlanServerConnectionListView, PlanServerConnectionView, PlanServerConnectionEditView, PlanServerConnectionDeleteView,
    SwitchPortZoneListView, SwitchPortZoneView, SwitchPortZoneEditView, SwitchPortZoneDeleteView
)
from .views.interchange import (
    CatalogListView, DesignApproveView, DesignDeleteView, DesignDetailView,
    DesignEditView, DesignExportView, DesignListView, ImportView,
)
# from .views.crd_views import FabricCRDListView, CRDDetailView, ApplyCRDView, DeleteCRDView

# Other Views
class TopologyView(TemplateView):
    template_name = 'netbox_hedgehog/topology.html'

app_name = 'netbox_hedgehog'

# Database-backed views
class OverviewView(TemplateView):
    template_name = 'netbox_hedgehog/overview.html'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['fabric_count'] = HedgehogFabric.objects.count()
        context['vpc_count'] = VPC.objects.count()
        context['recent_fabrics'] = HedgehogFabric.objects.order_by('-created')[:5]
        return context

# Fabric Views
#
# DIET-625: these are plain Django generic views, which perform no NetBox
# ObjectPermission checking of their own -- any authenticated user could list,
# create, modify, and delete fabric configuration (including its Kubernetes
# credentials). ObjectPermissionRequiredMixin is NetBox's conventional
# enforcement point: it evaluates model-level AND object-level grants and
# filters the queryset to permitted objects. FabricDetailView already inherits
# enforcement from NetBox's ObjectView and is left alone.
class FabricListView(ObjectPermissionRequiredMixin, ListView):
    model = HedgehogFabric
    queryset = HedgehogFabric.objects.all()
    template_name = 'netbox_hedgehog/fabric_list.html'
    context_object_name = 'fabrics'
    paginate_by = 25

    def get_required_permission(self):
        return 'netbox_hedgehog.view_hedgehogfabric'

class FabricDetailView(ObjectView):
    queryset = HedgehogFabric.objects.all()
    template_name = 'netbox_hedgehog/fabric_detail.html'

class FabricCreateView(ObjectPermissionRequiredMixin, CreateView):
    model = HedgehogFabric
    queryset = HedgehogFabric.objects.all()
    form_class = HedgehogFabricForm
    template_name = 'netbox_hedgehog/fabric_edit.html'
    success_url = reverse_lazy('plugins:netbox_hedgehog:fabric_list')

    def get_required_permission(self):
        return 'netbox_hedgehog.add_hedgehogfabric'

class FabricEditView(ObjectPermissionRequiredMixin, UpdateView):
    model = HedgehogFabric
    queryset = HedgehogFabric.objects.all()
    form_class = HedgehogFabricForm
    template_name = 'netbox_hedgehog/fabric_edit.html'
    success_url = reverse_lazy('plugins:netbox_hedgehog:fabric_list')

    def get_required_permission(self):
        return 'netbox_hedgehog.change_hedgehogfabric'

class FabricDeleteView(ObjectPermissionRequiredMixin, DeleteView):
    model = HedgehogFabric
    queryset = HedgehogFabric.objects.all()
    template_name = 'netbox_hedgehog/fabric_confirm_delete.html'
    success_url = reverse_lazy('plugins:netbox_hedgehog:fabric_list')

    def get_required_permission(self):
        return 'netbox_hedgehog.delete_hedgehogfabric'

# Other Views
class TopologyView(TemplateView):
    template_name = 'netbox_hedgehog/topology.html'

urlpatterns = [
    # Redirect plugin root to dashboard (preserves bookmarks/docs)
    path('', RedirectView.as_view(pattern_name='plugins:netbox_hedgehog:overview', permanent=False)),
    path('dashboard/', OverviewView.as_view(), name='overview'),

    # #684: paste-only portable interchange UI. Upload/API are deliberately absent.
    path('interchange/design-revisions/', DesignListView.as_view(), name='interchangedesignrevision_list'),
    path('interchange/catalog-versions/', CatalogListView.as_view(), name='interchangecatalogversion_list'),
    path('interchange/import/', ImportView.as_view(), name='interchange_import'),
    path('interchange/design-revisions/<int:pk>/', DesignDetailView.as_view(), name='interchangedesignrevision'),
    path('interchange/design-revisions/<int:pk>/edit/', DesignEditView.as_view(), name='interchangedesignrevision_edit'),
    path('interchange/design-revisions/<int:pk>/delete/', DesignDeleteView.as_view(), name='interchangedesignrevision_delete'),
    path('interchange/design-revisions/<int:pk>/export/', DesignExportView.as_view(), name='interchangedesignrevision_export'),
    path('interchange/design-revisions/<int:pk>/approve/', DesignApproveView.as_view(), name='interchangedesignrevision_approve'),

    # Fabric URLs
    path('fabrics/', FabricListView.as_view(), name='fabric_list'),
    path('fabrics/add/', FabricCreateView.as_view(), name='fabric_add'),
    path('fabrics/<int:pk>/', FabricDetailView.as_view(), name='fabric_detail'),
    path('fabrics/<int:pk>/edit/', FabricEditView.as_view(), name='fabric_edit'),
    path('fabrics/<int:pk>/delete/', FabricDeleteView.as_view(), name='fabric_delete'),
    path('fabrics/<int:pk>/sync/', SimpleFabricSyncView.as_view(), name='fabric_sync'),
    path('fabrics/<int:pk>/test-connection/', SimpleFabricTestConnectionView.as_view(), name='fabric_test_connection'),
    
    # CRD URLs - temporarily disabled
    # path('fabrics/<int:pk>/crds/', FabricCRDListView.as_view(), name='fabric_crds'),
    # path('fabrics/<int:fabric_pk>/crds/<str:crd_type>/<int:crd_pk>/', CRDDetailView.as_view(), name='crd_detail'),
    # path('fabrics/<int:fabric_pk>/crds/<str:crd_type>/<int:crd_pk>/apply/', ApplyCRDView.as_view(), name='crd_apply'),
    # path('fabrics/<int:fabric_pk>/crds/<str:crd_type>/<int:crd_pk>/delete/', DeleteCRDView.as_view(), name='crd_delete'),
    
    # VPC URLs
    path('vpcs/', VPCListView.as_view(), name='vpc_list'),
    path('vpcs/add/', VPCEditView.as_view(), name='vpc_add'),
    path('vpcs/<int:pk>/', VPCView.as_view(), name='vpc'),
    path('vpcs/<int:pk>/edit/', VPCEditView.as_view(), name='vpc_edit'),
    path('vpcs/<int:pk>/delete/', VPCDeleteView.as_view(), name='vpc_delete'),
    path('vpcs/<int:pk>/changelog/', VPCView.as_view(), name='vpc_changelog'),
    
    # External URLs
    path('externals/', ExternalListView.as_view(), name='external_list'),
    path('externals/add/', ExternalEditView.as_view(), name='external_add'),
    path('externals/<int:pk>/', ExternalView.as_view(), name='external_detail'),
    path('externals/<int:pk>/edit/', ExternalEditView.as_view(), name='external_edit'),
    path('externals/<int:pk>/delete/', ExternalDeleteView.as_view(), name='external_delete'),
    path('externals/<int:pk>/changelog/', ExternalView.as_view(), name='external_changelog'),
    
    # IPv4Namespace URLs
    path('ipv4namespaces/', IPv4NamespaceListView.as_view(), name='ipv4namespace_list'),
    path('ipv4namespaces/add/', IPv4NamespaceEditView.as_view(), name='ipv4namespace_add'),
    path('ipv4namespaces/<int:pk>/', IPv4NamespaceView.as_view(), name='ipv4namespace'),
    path('ipv4namespaces/<int:pk>/edit/', IPv4NamespaceEditView.as_view(), name='ipv4namespace_edit'),
    path('ipv4namespaces/<int:pk>/delete/', IPv4NamespaceDeleteView.as_view(), name='ipv4namespace_delete'),
    path('ipv4namespaces/<int:pk>/changelog/', IPv4NamespaceView.as_view(), name='ipv4namespace_changelog'),
    
    # ExternalAttachment URLs
    path('external-attachments/', ExternalAttachmentListView.as_view(), name='externalattachment_list'),
    path('external-attachments/add/', ExternalAttachmentEditView.as_view(), name='externalattachment_add'),
    path('external-attachments/<int:pk>/', ExternalAttachmentView.as_view(), name='externalattachment_detail'),
    path('external-attachments/<int:pk>/edit/', ExternalAttachmentEditView.as_view(), name='externalattachment_edit'),
    path('external-attachments/<int:pk>/delete/', ExternalAttachmentDeleteView.as_view(), name='externalattachment_delete'),
    path('external-attachments/<int:pk>/changelog/', ExternalAttachmentView.as_view(), name='externalattachment_changelog'),
    
    # ExternalPeering URLs
    path('external-peerings/', ExternalPeeringListView.as_view(), name='externalpeering_list'),
    path('external-peerings/add/', ExternalPeeringEditView.as_view(), name='externalpeering_add'),
    path('external-peerings/<int:pk>/', ExternalPeeringView.as_view(), name='externalpeering_detail'),
    path('external-peerings/<int:pk>/edit/', ExternalPeeringEditView.as_view(), name='externalpeering_edit'),
    path('external-peerings/<int:pk>/delete/', ExternalPeeringDeleteView.as_view(), name='externalpeering_delete'),
    path('external-peerings/<int:pk>/changelog/', ExternalPeeringView.as_view(), name='externalpeering_changelog'),
    
    # VPCAttachment URLs
    path('vpc-attachments/', VPCAttachmentListView.as_view(), name='vpcattachment_list'),
    path('vpc-attachments/add/', VPCAttachmentEditView.as_view(), name='vpcattachment_add'),
    path('vpc-attachments/<int:pk>/', VPCAttachmentView.as_view(), name='vpcattachment_detail'),
    path('vpc-attachments/<int:pk>/edit/', VPCAttachmentEditView.as_view(), name='vpcattachment_edit'),
    path('vpc-attachments/<int:pk>/delete/', VPCAttachmentDeleteView.as_view(), name='vpcattachment_delete'),
    path('vpc-attachments/<int:pk>/changelog/', VPCAttachmentView.as_view(), name='vpcattachment_changelog'),
    
    # VPCPeering URLs
    path('vpc-peerings/', VPCPeeringListView.as_view(), name='vpcpeering_list'),
    path('vpc-peerings/add/', VPCPeeringEditView.as_view(), name='vpcpeering_add'),
    path('vpc-peerings/<int:pk>/', VPCPeeringView.as_view(), name='vpcpeering_detail'),
    path('vpc-peerings/<int:pk>/edit/', VPCPeeringEditView.as_view(), name='vpcpeering_edit'),
    path('vpc-peerings/<int:pk>/delete/', VPCPeeringDeleteView.as_view(), name='vpcpeering_delete'),
    path('vpc-peerings/<int:pk>/changelog/', VPCPeeringView.as_view(), name='vpcpeering_changelog'),
    
    # Wiring API URLs
    # Connection URLs
    path('connections/', ConnectionListView.as_view(), name='connection_list'),
    path('connections/add/', ConnectionEditView.as_view(), name='connection_add'),
    path('connections/<int:pk>/', ConnectionView.as_view(), name='connection'),
    path('connections/<int:pk>/edit/', ConnectionEditView.as_view(), name='connection_edit'),
    path('connections/<int:pk>/delete/', ConnectionDeleteView.as_view(), name='connection_delete'),
    path('connections/<int:pk>/changelog/', ConnectionView.as_view(), name='connection_changelog'),
    
    # Switch URLs
    path('switches/', SwitchListView.as_view(), name='switch_list'),
    path('switches/add/', SwitchEditView.as_view(), name='switch_add'),
    path('switches/<int:pk>/', SwitchView.as_view(), name='switch'),
    path('switches/<int:pk>/edit/', SwitchEditView.as_view(), name='switch_edit'),
    path('switches/<int:pk>/delete/', SwitchDeleteView.as_view(), name='switch_delete'),
    path('switches/<int:pk>/changelog/', SwitchView.as_view(), name='switch_changelog'),
    
    # Server URLs
    path('servers/', ServerListView.as_view(), name='server_list'),
    path('servers/add/', ServerEditView.as_view(), name='server_add'),
    path('servers/<int:pk>/', ServerView.as_view(), name='server'),
    path('servers/<int:pk>/edit/', ServerEditView.as_view(), name='server_edit'),
    path('servers/<int:pk>/delete/', ServerDeleteView.as_view(), name='server_delete'),
    path('servers/<int:pk>/changelog/', ServerView.as_view(), name='server_changelog'),
    
    # SwitchGroup URLs
    path('switch-groups/', SwitchGroupListView.as_view(), name='switchgroup_list'),
    path('switch-groups/add/', SwitchGroupEditView.as_view(), name='switchgroup_add'),
    path('switch-groups/<int:pk>/', SwitchGroupView.as_view(), name='switchgroup'),
    path('switch-groups/<int:pk>/edit/', SwitchGroupEditView.as_view(), name='switchgroup_edit'),
    path('switch-groups/<int:pk>/delete/', SwitchGroupDeleteView.as_view(), name='switchgroup_delete'),
    path('switch-groups/<int:pk>/changelog/', SwitchGroupView.as_view(), name='switchgroup_changelog'),
    
    # VLANNamespace URLs
    path('vlan-namespaces/', VLANNamespaceListView.as_view(), name='vlannamespace_list'),
    path('vlan-namespaces/add/', VLANNamespaceEditView.as_view(), name='vlannamespace_add'),
    path('vlan-namespaces/<int:pk>/', VLANNamespaceView.as_view(), name='vlannamespace'),
    path('vlan-namespaces/<int:pk>/edit/', VLANNamespaceEditView.as_view(), name='vlannamespace_edit'),
    path('vlan-namespaces/<int:pk>/delete/', VLANNamespaceDeleteView.as_view(), name='vlannamespace_delete'),
    path('vlan-namespaces/<int:pk>/changelog/', VLANNamespaceView.as_view(), name='vlannamespace_changelog'),

    # Topology Planning URLs (DIET)
    # BreakoutOption URLs
    path('breakout-options/', BreakoutOptionListView.as_view(), name='breakoutoption_list'),
    path('breakout-options/add/', BreakoutOptionEditView.as_view(), name='breakoutoption_add'),
    path('breakout-options/<int:pk>/', BreakoutOptionView.as_view(), name='breakoutoption'),
    path('breakout-options/<int:pk>/edit/', BreakoutOptionEditView.as_view(), name='breakoutoption_edit'),
    path('breakout-options/<int:pk>/delete/', BreakoutOptionDeleteView.as_view(), name='breakoutoption_delete'),
    path('breakout-options/<int:pk>/changelog/', BreakoutOptionView.as_view(), name='breakoutoption_changelog'),

    # DeviceTypeExtension URLs
    path('device-type-extensions/', DeviceTypeExtensionListView.as_view(), name='devicetypeextension_list'),
    path('device-type-extensions/add/', DeviceTypeExtensionEditView.as_view(), name='devicetypeextension_add'),
    path('device-type-extensions/<int:pk>/', DeviceTypeExtensionView.as_view(), name='devicetypeextension'),
    path('device-type-extensions/<int:pk>/edit/', DeviceTypeExtensionEditView.as_view(), name='devicetypeextension_edit'),
    path('device-type-extensions/<int:pk>/delete/', DeviceTypeExtensionDeleteView.as_view(), name='devicetypeextension_delete'),
    path('device-type-extensions/<int:pk>/changelog/', DeviceTypeExtensionView.as_view(), name='devicetypeextension_changelog'),

    # TopologyPlan URLs (DIET-004)
    path('topology-plans/', TopologyPlanListView.as_view(), name='topologyplan_list'),
    path('topology-plans/add/', TopologyPlanEditView.as_view(), name='topologyplan_add'),
    path('topology-plans/<int:pk>/', TopologyPlanView.as_view(), name='topologyplan_detail'),
    path('topology-plans/<int:pk>/edit/', TopologyPlanEditView.as_view(), name='topologyplan_edit'),
    path('topology-plans/<int:pk>/delete/', TopologyPlanDeleteView.as_view(), name='topologyplan_delete'),
    path('topology-plans/<int:pk>/changelog/', TopologyPlanView.as_view(), name='topologyplan_changelog'),
    path('topology-plans/<int:pk>/generate/', TopologyPlanGenerateView.as_view(), name='topologyplan_generate'),
    path('topology-plans/<int:pk>/generate-update/', TopologyPlanGenerateUpdateView.as_view(), name='topologyplan_generate_update'),
    path('topology-plans/<int:pk>/recalculate/', TopologyPlanRecalculateView.as_view(), name='topologyplan_recalculate'),
    path('topology-plans/<int:pk>/native-export/', NativeWiringExportView.as_view(), name='topologyplan_native_export'),
    path('topology-plans/<int:pk>/export/', TopologyPlanExportView.as_view(), name='topologyplan_export'),
    path('topology-plans/<int:pk>/bom.csv', TopologyPlanBOMCSVView.as_view(), name='topologyplan_bom_csv'),
    path('topology-plans/<int:pk>/bom-per-device.csv', TopologyPlanBOMPerDeviceCSVView.as_view(), name='topologyplan_bom_per_device_csv'),
    path('topology-plans/<int:pk>/bom-comparison.csv', TopologyPlanBOMComparisonCSVView.as_view(), name='topologyplan_bom_comparison_csv'),

    # PlanServerClass URLs (DIET-004)
    path('plan-server-classes/', PlanServerClassListView.as_view(), name='planserverclass_list'),
    path('plan-locality-ranges/', PlanLocalityRangeListView.as_view(), name='planlocalityrange_list'),
    path('plan-server-classes/add/', PlanServerClassEditView.as_view(), name='planserverclass_add'),
    path('plan-server-classes/<int:pk>/', PlanServerClassView.as_view(), name='planserverclass_detail'),
    path('plan-server-classes/<int:pk>/edit/', PlanServerClassEditView.as_view(), name='planserverclass_edit'),
    path('plan-server-classes/<int:pk>/delete/', PlanServerClassDeleteView.as_view(), name='planserverclass_delete'),
    path('plan-server-classes/<int:pk>/changelog/', PlanServerClassView.as_view(), name='planserverclass_changelog'),

    # PlanSwitchClass URLs (DIET-004)
    path('plan-switch-classes/', PlanSwitchClassListView.as_view(), name='planswitchclass_list'),
    path('plan-switch-classes/add/', PlanSwitchClassEditView.as_view(), name='planswitchclass_add'),
    path('plan-switch-classes/<int:pk>/', PlanSwitchClassView.as_view(), name='planswitchclass_detail'),
    path('plan-switch-classes/<int:pk>/edit/', PlanSwitchClassEditView.as_view(), name='planswitchclass_edit'),
    path('plan-switch-classes/<int:pk>/delete/', PlanSwitchClassDeleteView.as_view(), name='planswitchclass_delete'),
    path('plan-switch-classes/<int:pk>/changelog/', PlanSwitchClassView.as_view(), name='planswitchclass_changelog'),

    # PlanServerNIC URLs (DIET-294)
    path('plan-server-nics/', PlanServerNICListView.as_view(), name='planservernic_list'),
    path('plan-server-nics/add/', PlanServerNICEditView.as_view(), name='planservernic_add'),
    path('plan-server-nics/<int:pk>/', PlanServerNICView.as_view(), name='planservernic_detail'),
    path('plan-server-nics/<int:pk>/edit/', PlanServerNICEditView.as_view(), name='planservernic_edit'),
    path('plan-server-nics/<int:pk>/delete/', PlanServerNICDeleteView.as_view(), name='planservernic_delete'),
    path('plan-server-nics/<int:pk>/changelog/', PlanServerNICView.as_view(), name='planservernic_changelog'),

    # PlanServerConnection URLs (DIET-005)
    path('plan-server-connections/', PlanServerConnectionListView.as_view(), name='planserverconnection_list'),
    path('plan-server-connections/add/', PlanServerConnectionEditView.as_view(), name='planserverconnection_add'),
    path('plan-server-connections/<int:pk>/', PlanServerConnectionView.as_view(), name='planserverconnection_detail'),
    path('plan-server-connections/<int:pk>/edit/', PlanServerConnectionEditView.as_view(), name='planserverconnection_edit'),
    path('plan-server-connections/<int:pk>/delete/', PlanServerConnectionDeleteView.as_view(), name='planserverconnection_delete'),
    path('plan-server-connections/<int:pk>/changelog/', PlanServerConnectionView.as_view(), name='planserverconnection_changelog'),

    # SwitchPortZone URLs (DIET-011)
    path('switch-port-zones/', SwitchPortZoneListView.as_view(), name='switchportzone_list'),
    path('switch-port-zones/add/', SwitchPortZoneEditView.as_view(), name='switchportzone_add'),
    path('switch-port-zones/<int:pk>/', SwitchPortZoneView.as_view(), name='switchportzone'),
    path('switch-port-zones/<int:pk>/edit/', SwitchPortZoneEditView.as_view(), name='switchportzone_edit'),
    path('switch-port-zones/<int:pk>/delete/', SwitchPortZoneDeleteView.as_view(), name='switchportzone_delete'),
    path('switch-port-zones/<int:pk>/changelog/', SwitchPortZoneView.as_view(), name='switchportzone_changelog'),

    # Other URLs
    path('topology/', TopologyView.as_view(), name='topology'),
]

# ---------------------------------------------------------------------------
# DIET-653: NetBox-conventional UI detail route names.
#
# NetBox's NetBoxURLHyperlinkedIdentityField resolves a model's UI URL via
# utilities.views.get_viewname(model) -- with action=None, giving
# `plugins:<app>:<modelname>` and NO `_detail` suffix.
#
# That field lives on NetBoxModelSerializer, and extras.events.
# serialize_for_event() runs the serializer on EVERY create/update/delete.
# Where the route name does not match, the lookup raises AFTER the write has
# landed: the object is changed, no audit record is written, and the caller
# gets a 500.
#
# Most plugin routes already use the bare convention (vpc, switch, server,
# connection, switchgroup, vlannamespace, ipv4namespace) and are unaffected.
# The six below used a `_detail` suffix -- or, for the fabric, a name that does
# not match its model name (`fabric_detail` vs model `hedgehogfabric`).
#
# These aliases are ADDITIVE: the original names are kept so existing reverse()
# calls in views, templates and redirects continue to work.
urlpatterns += [
    path('fabrics/<int:pk>/', FabricDetailView.as_view(), name='hedgehogfabric'),
    path('externals/<int:pk>/', ExternalView.as_view(), name='external'),
    path('external-attachments/<int:pk>/', ExternalAttachmentView.as_view(), name='externalattachment'),
    path('external-peerings/<int:pk>/', ExternalPeeringView.as_view(), name='externalpeering'),
    path('vpc-attachments/<int:pk>/', VPCAttachmentView.as_view(), name='vpcattachment'),
    path('vpc-peerings/<int:pk>/', VPCPeeringView.as_view(), name='vpcpeering'),
]
