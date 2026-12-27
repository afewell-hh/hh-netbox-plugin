"""
Django management command to set up test data for browser UX tests.

This creates topology plans with known configurations that browser tests
can use to validate the UI.

Usage:
    docker compose exec netbox python manage.py setup_ux_test_data

    # With cleanup flag to remove old test data first:
    docker compose exec netbox python manage.py setup_ux_test_data --clean
"""

from django.core.management.base import BaseCommand
from django.db import transaction
from dcim.models import DeviceType, InterfaceTemplate, Manufacturer, ModuleType
from dcim.models import Cable, Device, Interface
from extras.models import Tag

from netbox_hedgehog.services.rack_history import check_cleanup
from netbox_hedgehog.models.topology_planning import (
    TopologyPlan,
    PlanServerClass,
    PlanServerNIC,
    PlanSwitchClass,
    PlanServerConnection,
    DeviceTypeExtension,
    BreakoutOption,
    SwitchPortZone,
    GenerationState,
    NamingTemplate,
    PlanLocalityRange,
)
from netbox_hedgehog.choices import (
    TopologyPlanStatusChoices,
    ServerClassCategoryChoices,
    FabricClassChoices,
    HedgehogRoleChoices,
    ConnectionDistributionChoices,
    ConnectionTypeChoices,
    PortZoneTypeChoices,
    AllocationStrategyChoices,
    DeviceCategoryChoices,
)


class Command(BaseCommand):
    help = 'Set up test data for browser UX tests'

    def add_arguments(self, parser):
        parser.add_argument(
            '--clean',
            action='store_true',
            help='Remove existing UX test data before creating new data',
        )

    def handle(self, *args, **options):
        if options['clean']:
            self.stdout.write('🧹 Cleaning up existing UX test data...')
            self._cleanup_test_data()

        self.stdout.write('📦 Creating UX test data...')

        try:
            with transaction.atomic():
                # Create reference data
                manufacturer, breakout_option, device_ext, nic_module_type = self._create_reference_data()

                # Create test plans
                plan1 = self._create_test_plan_1(manufacturer, breakout_option, device_ext, nic_module_type)
                plan2 = self._create_test_plan_2(manufacturer, breakout_option, device_ext, nic_module_type)
                empty_plan = self._create_empty_plan()
                acceptance_plan = self._create_acceptance_plan(manufacturer, breakout_option, device_ext, nic_module_type)

                # Pre-generate plan2 so we can test regeneration warning
                self.stdout.write('\n  Pre-generating Plan 2 for regeneration tests...')
                self._generate_plan(plan2)

                # Create limited-permission user for permission tests
                self.stdout.write('  Creating limited-permission user...')
                self._create_limited_user()

                self.stdout.write(self.style.SUCCESS('\n✅ Test data created successfully!'))
                self.stdout.write('\nCreated Plans:')
                self.stdout.write(f'  1. {plan1.name} (ID: {plan1.pk}) - Ready for generation')
                self.stdout.write(f'  2. {plan2.name} (ID: {plan2.pk}) - Pre-generated for regeneration tests')
                self.stdout.write(f'  3. {empty_plan.name} (ID: {empty_plan.pk}) - Empty plan for warnings')

                self.stdout.write(f'  4. {acceptance_plan.name} (ID: {acceptance_plan.pk}) - Ungenerated accuracy fixture')

                self.stdout.write('\nCreated Users:')
                self.stdout.write('  - admin / admin (superuser)')
                self.stdout.write('  - viewer / viewer (view-only permissions)')

                self.stdout.write('\n📝 Next steps:')
                self.stdout.write('  - Run browser tests: python3 -m pytest -v')
                self.stdout.write('  - Tests will use these plans and users to validate the UI')

        except Exception as e:
            self.stdout.write(self.style.ERROR(f'\n❌ Error creating test data: {str(e)}'))
            raise

    @transaction.atomic
    def _cleanup_test_data(self):
        """Remove existing UX test data.

        IMPORTANT (DIET-616): generated inventory is deleted **scoped to the UX
        fixture plan IDs** via ``custom_field_data.hedgehog_plan_id``, NOT by the
        shared ``hedgehog-generated`` tag. Using the tag as the sole scope would
        destroy unrelated generated DIET plans in the same instance. Devices
        cascade their interfaces, so scoped device deletion is sufficient.
        """
        from dcim.models import Rack

        ids = check_cleanup(TopologyPlan.objects.filter(name__startswith='UX Test Plan'))
        plans = TopologyPlan.objects.filter(pk__in=ids)
        ux_plan_ids = [str(pk) for pk in ids]

        if ux_plan_ids:
            # Dependency order: cables -> devices (cascade interfaces) -> racks;
            # each strictly scoped to UX plan IDs.
            Cable.objects.filter(
                custom_field_data__hedgehog_plan_id__in=ux_plan_ids
            ).delete()
            Device.objects.filter(
                custom_field_data__hedgehog_plan_id__in=ux_plan_ids
            ).delete()
            # Locality rows + racks exist only if a UX plan used rack placement;
            # scoped deletes are safe no-ops otherwise. Errors must abort --clean,
            # not be swallowed (PlanLocalityRange is a binding installed model).
            PlanLocalityRange.objects.filter(plan__in=plans).delete()
            Rack.objects.filter(
                custom_field_data__hedgehog_plan_id__in=ux_plan_ids
            ).delete()

        # Delete in dependency order due to PROTECT on target_zone
        PlanServerConnection.objects.filter(server_class__plan__in=plans).delete()
        SwitchPortZone.objects.filter(switch_class__plan__in=plans).delete()
        PlanSwitchClass.objects.filter(plan__in=plans).delete()
        PlanServerClass.objects.filter(plan__in=plans).delete()
        GenerationState.objects.filter(plan__in=plans).delete()
        deleted_count = plans.delete()[0]

        if deleted_count > 0:
            self.stdout.write(f'  Deleted {deleted_count} test plans')

        # Delete viewer user
        from django.contrib.auth import get_user_model
        User = get_user_model()
        viewer_deleted = User.objects.filter(username='viewer').delete()[0]
        if viewer_deleted > 0:
            self.stdout.write(f'  Deleted viewer user')

        # Delete test site
        from dcim.models import Site
        site_deleted = Site.objects.filter(slug='ux-test-site').delete()[0]
        if site_deleted > 0:
            self.stdout.write(f'  Deleted test site')

    def _create_reference_data(self):
        """Create manufacturer, device types, extensions, breakout options"""
        self.stdout.write('  Creating reference data...')

        # Manufacturer
        manufacturer, _ = Manufacturer.objects.get_or_create(
            name='UX Test Vendor',
            defaults={'slug': 'ux-test-vendor'}
        )

        # Switch DeviceType
        switch_type, _ = DeviceType.objects.get_or_create(
            manufacturer=manufacturer,
            model='UX-Test-Switch-800G',
            defaults={'slug': 'ux-test-switch-800g'}
        )

        # Server DeviceType
        server_type, _ = DeviceType.objects.get_or_create(
            manufacturer=manufacturer,
            model='UX-Test-Server',
            defaults={'slug': 'ux-test-server'}
        )

        # Breakout option
        breakout_option, _ = BreakoutOption.objects.get_or_create(
            breakout_id='4x200g-ux-test',
            defaults={
                'from_speed': 800,
                'logical_ports': 4,
                'logical_speed': 200
            }
        )

        # Device type extension
        device_ext, _ = DeviceTypeExtension.objects.get_or_create(
            device_type=switch_type,
            defaults={
                'native_speed': 800,
                'supported_breakouts': ['1x800g', '2x400g', '4x200g'],
                'mclag_capable': False,
                'hedgehog_roles': ['spine', 'server-leaf'],
                # Required by the YAML generator so Export YAML succeeds for
                # generated plans (matches real profile-imported switches).
                'hedgehog_profile_name': 'ux-test-switch-800g',
            }
        )
        # Ensure the profile name is set even if the extension already existed
        # from a prior (pre-fix) fixture run under --keepdb/--clean.
        if not device_ext.hedgehog_profile_name:
            device_ext.hedgehog_profile_name = 'ux-test-switch-800g'
            device_ext.save(update_fields=['hedgehog_profile_name'])

        nic_module_type, _ = ModuleType.objects.get_or_create(
            manufacturer=manufacturer,
            model='UX-Test-200G-NIC',
        )
        for port_name in ('p0', 'p1'):
            InterfaceTemplate.objects.get_or_create(
                module_type=nic_module_type,
                name=port_name,
                defaults={'type': '200gbase-x-qsfp112'},
            )

        self.stdout.write('    ✓ Reference data ready')
        return manufacturer, breakout_option, device_ext, nic_module_type

    def _create_test_plan_1(self, manufacturer, breakout_option, device_ext, nic_module_type):
        """Create primary test plan with servers and switches"""
        self.stdout.write('  Creating Test Plan 1 (primary)...')

        # Create plan
        plan = TopologyPlan.objects.create(
            name='UX Test Plan 1 - Generate Devices',
            description='Test plan for browser UX tests - validates Generate Devices workflow',
            status=TopologyPlanStatusChoices.DRAFT
        )

        # Get server device type
        server_type = DeviceType.objects.get(model='UX-Test-Server', manufacturer=manufacturer)

        # Create server class
        server_class = PlanServerClass.objects.create(
            plan=plan,
            server_class_id='ux-test-servers',
            category=ServerClassCategoryChoices.GPU,
            quantity=3,  # 3 servers for testing
            gpus_per_server=8,
            server_device_type=server_type
        )
        nic = PlanServerNIC.objects.create(
            server_class=server_class,
            nic_id='nic-fe',
            module_type=nic_module_type,
        )

        # Create switch class
        switch_class = PlanSwitchClass.objects.create(
            plan=plan,
            switch_class_id='ux-test-frontend-leaf',
            fabric_name='frontend',
            fabric_class=FabricClassChoices.MANAGED,
            hedgehog_role=HedgehogRoleChoices.SERVER_LEAF,
            device_type_extension=device_ext,
            uplink_ports_per_switch=4,
            mclag_pair=False,
            calculated_quantity=2,  # Will be recalculated
            override_quantity=None
        )

        # Create port zone
        server_zone = SwitchPortZone.objects.create(
            switch_class=switch_class,
            zone_name='server-downlinks',
            zone_type=PortZoneTypeChoices.SERVER,
            port_spec='1-60',
            breakout_option=breakout_option,
            allocation_strategy=AllocationStrategyChoices.SEQUENTIAL,
            priority=100
        )

        # Create connection
        PlanServerConnection.objects.create(
            server_class=server_class,
            nic=nic,
            connection_id='ux-test-frontend',
            connection_name='Frontend Connection',
            ports_per_connection=2,
            hedgehog_conn_type=ConnectionTypeChoices.UNBUNDLED,
            distribution=ConnectionDistributionChoices.ALTERNATING,
            target_zone=server_zone,
            speed=200
        )

        self.stdout.write('    ✓ Test Plan 1 created')
        return plan

    def _create_test_plan_2(self, manufacturer, breakout_option, device_ext, nic_module_type):
        """Create second test plan for multi-plan isolation testing"""
        self.stdout.write('  Creating Test Plan 2 (multi-plan)...')

        plan = TopologyPlan.objects.create(
            name='UX Test Plan 2 - Multi-Plan Isolation',
            description='Second plan to test that regenerating Plan 1 does not affect Plan 2',
            status=TopologyPlanStatusChoices.DRAFT
        )

        server_type = DeviceType.objects.get(model='UX-Test-Server', manufacturer=manufacturer)

        server_class = PlanServerClass.objects.create(
            plan=plan,
            server_class_id='ux-test-servers-plan2',
            category=ServerClassCategoryChoices.INFRASTRUCTURE,
            quantity=2,
            server_device_type=server_type
        )
        nic = PlanServerNIC.objects.create(
            server_class=server_class,
            nic_id='nic-fe',
            module_type=nic_module_type,
        )

        switch_class = PlanSwitchClass.objects.create(
            plan=plan,
            switch_class_id='ux-test-leaf-plan2',
            fabric_name='frontend',
            fabric_class=FabricClassChoices.MANAGED,
            hedgehog_role=HedgehogRoleChoices.SERVER_LEAF,
            device_type_extension=device_ext,
            uplink_ports_per_switch=4,
            mclag_pair=False,
            calculated_quantity=1,
        )

        server_zone = SwitchPortZone.objects.create(
            switch_class=switch_class,
            zone_name='server-downlinks',
            zone_type=PortZoneTypeChoices.SERVER,
            port_spec='1-60',
            breakout_option=breakout_option,
            allocation_strategy=AllocationStrategyChoices.SEQUENTIAL,
            priority=100
        )

        PlanServerConnection.objects.create(
            server_class=server_class,
            nic=nic,
            connection_id='ux-test-conn-plan2',
            connection_name='Plan 2 Connection',
            ports_per_connection=1,
            hedgehog_conn_type=ConnectionTypeChoices.UNBUNDLED,
            distribution=ConnectionDistributionChoices.SAME_SWITCH,
            target_zone=server_zone,
            speed=200
        )

        self.stdout.write('    ✓ Test Plan 2 created')
        return plan

    def _create_acceptance_plan(self, manufacturer, breakout_option, device_ext, nic_module_type):
        """Small independent intent for the continuous browser accuracy journey.

        Three (then four) servers, one 200G link each, one leaf with eight
        sequential logical slots. No inventory is generated for this plan here.
        """
        plan = TopologyPlan.objects.create(
            name='UX Test Plan 4 - Topology Accuracy',
            status=TopologyPlanStatusChoices.DRAFT)
        for category, pattern in (
            (DeviceCategoryChoices.SERVER, '{class}-{index:03d}'),
            (DeviceCategoryChoices.LEAF, '{class}-{index:02d}'),
        ):
            NamingTemplate.objects.create(plan=plan, device_category=category, pattern=pattern)
        server = PlanServerClass.objects.create(
            plan=plan, server_class_id='ux-acceptance-server',
            category=ServerClassCategoryChoices.INFRASTRUCTURE, quantity=3,
            server_device_type=DeviceType.objects.get(model='UX-Test-Server', manufacturer=manufacturer))
        nic = PlanServerNIC.objects.create(server_class=server, nic_id='nic-fe', module_type=nic_module_type)
        leaf = PlanSwitchClass.objects.create(
            plan=plan, switch_class_id='ux-acceptance-leaf',
            fabric_name='frontend', fabric_class=FabricClassChoices.MANAGED,
            hedgehog_role=HedgehogRoleChoices.SERVER_LEAF, device_type_extension=device_ext,
            uplink_ports_per_switch=0, mclag_pair=False, calculated_quantity=0)
        zone = SwitchPortZone.objects.create(
            switch_class=leaf, zone_name='acceptance-downlinks', zone_type=PortZoneTypeChoices.SERVER,
            port_spec='1-2', breakout_option=breakout_option,
            allocation_strategy=AllocationStrategyChoices.SEQUENTIAL, priority=100)
        PlanServerConnection.objects.create(
            server_class=server, nic=nic, port_index=0,
            connection_id='acceptance-frontend', connection_name='Acceptance Frontend',
            ports_per_connection=1, hedgehog_conn_type=ConnectionTypeChoices.UNBUNDLED,
            distribution=ConnectionDistributionChoices.SAME_SWITCH, target_zone=zone, speed=200)
        return plan

    def _create_empty_plan(self):
        """Create empty plan to test warning messages"""
        self.stdout.write('  Creating Empty Plan (for warnings)...')

        plan = TopologyPlan.objects.create(
            name='UX Test Plan 3 - Empty (Warnings)',
            description='Empty plan to test that preview shows warnings',
            status=TopologyPlanStatusChoices.DRAFT
        )

        self.stdout.write('    ✓ Empty Plan created')
        return plan

    def _generate_plan(self, plan):
        """Pre-generate devices for a plan to test regeneration warnings"""
        from netbox_hedgehog.services.device_generator import DeviceGenerator
        from dcim.models import Site

        # Get or create a site for the generated devices
        site, _ = Site.objects.get_or_create(
            name='UX Test Site',
            defaults={'slug': 'ux-test-site'}
        )

        # Generate devices using the DeviceGenerator service
        generator = DeviceGenerator(plan, site)
        result = generator.generate_all()

        self.stdout.write(f'    ✓ Plan pre-generated ({result.device_count} devices, {result.cable_count} cables)')

    def _create_limited_user(self):
        """Create a user with view-only permissions for permission tests"""
        from django.contrib.auth import get_user_model
        from django.contrib.auth.models import Permission
        from django.contrib.contenttypes.models import ContentType

        User = get_user_model()

        # Delete existing viewer user if exists
        User.objects.filter(username='viewer').delete()

        # Create viewer user
        viewer = User.objects.create_user(
            username='viewer',
            email='viewer@example.com',
            password='viewer',
            is_active=True
        )

        # Grant real view-only access. NetBox enforces object-type permissions
        # via ObjectPermission (Django user_permissions alone are NOT honored by
        # NetBox's permission backend), so the viewer must get a view-scoped
        # ObjectPermission to actually see plans while remaining unable to
        # generate (no change_topologyplan).
        content_type = ContentType.objects.get_for_model(TopologyPlan)
        view_permission = Permission.objects.get(
            content_type=content_type,
            codename='view_topologyplan'
        )
        viewer.user_permissions.add(view_permission)  # harmless; kept for clarity

        from users.models import ObjectPermission
        ObjectPermission.objects.filter(name='ux-viewer-view-plans').delete()
        obj_perm = ObjectPermission.objects.create(
            name='ux-viewer-view-plans',
            actions=['view'],
        )
        obj_perm.object_types.add(content_type)
        obj_perm.users.add(viewer)

        self.stdout.write('    ✓ Viewer user created (username: viewer, password: viewer)')
