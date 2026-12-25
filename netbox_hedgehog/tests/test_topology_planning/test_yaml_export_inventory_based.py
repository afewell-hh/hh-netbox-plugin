"""
Integration Tests for Inventory-Based YAML Export (DIET-139)

These tests validate that YAML export reads from NetBox inventory
(Devices, Interfaces, Cables) created by device generation, ensuring
correct port naming with breakout suffixes (E1/x/y format).

Spec: docs/DIET-139-SPECIFICATION.md
Architecture: docs/DIET-139-ARCHITECTURE.md
"""

from io import StringIO

import yaml
from django.core.management import call_command
from django.test import TestCase, Client
from django.urls import reverse
from django.contrib.auth import get_user_model

from dcim.models import Device, Interface, Cable, DeviceType, DeviceRole, Manufacturer, Site, InterfaceTemplate, ModuleType

from netbox_hedgehog.models.topology_planning import (
    TopologyPlan,
    PlanServerClass,
    PlanSwitchClass,
    PlanMCLAGDomain,
    DeviceTypeExtension,
    PlanServerConnection,
    PlanServerNIC,
    SwitchPortZone,
    GenerationState,
    BreakoutOption,
)
from netbox_hedgehog.choices import (
    ServerClassCategoryChoices,
    FabricTypeChoices,
    HedgehogRoleChoices,
    ConnectionDistributionChoices,
    ConnectionTypeChoices,
    PortZoneTypeChoices,
    AllocationStrategyChoices,
    GenerationStatusChoices,
)
from netbox_hedgehog.services.device_generator import DeviceGenerator

User = get_user_model()


class ImportedSwitchExportTestCase(TestCase):
    """DIET-816: exercise the installed catalog without case or browser fixtures."""

    def test_bundled_catalog_supplies_export_profiles(self):
        from .test_reference_data_bootstrap import REQUIRED_SWITCH_SLUGS

        # Model a pre-fix install even when the test DB has already run post_migrate.
        profiles = REQUIRED_SWITCH_SLUGS - {"celestica-es1000"}
        extensions = DeviceTypeExtension.objects.filter(device_type__slug__in=profiles)
        extensions.update(hedgehog_profile_name=None)
        call_command("load_diet_reference_data", stdout=StringIO())
        self.assertCountEqual(
            extensions.values_list("device_type__slug", "hedgehog_profile_name"),
            [(name, name) for name in profiles],
        )
        # The static management switch has no source profile.
        management = DeviceTypeExtension.objects.get(device_type__slug="celestica-es1000")
        self.assertFalse(management.hedgehog_profile_name)

    def test_repeat_import_repairs_blanks_and_preserves_custom_profiles(self):
        call_command("load_diet_reference_data", stdout=StringIO())
        expected = {}
        for slug, previous in (
            ("celestica-ds5000", ""),
            ("celestica-ds5000-clsp", None),
            ("supermicro-sse-c4632sb", "site-specific-profile"),
        ):
            ext = DeviceTypeExtension.objects.get(device_type__slug=slug)
            ext.hedgehog_profile_name = previous
            ext.save()
            expected[ext.pk] = previous or slug

        for _ in range(2):
            call_command("load_diet_reference_data", stdout=StringIO())
            actual = DeviceTypeExtension.objects.filter(pk__in=expected)
            self.assertEqual(dict(actual.values_list("pk", "hedgehog_profile_name")), expected)

    def test_first_plan_exports_profile_and_actual_breakout_links(self):
        call_command("load_diet_reference_data", stdout=StringIO())
        user = User.objects.create_superuser(username="catalog-admin", password="test")
        self.client.force_login(user)
        plan = TopologyPlan.objects.create(name="First DIET lab", created_by=user)
        server = PlanServerClass.objects.create(
            plan=plan, server_class_id="lab-server", category=ServerClassCategoryChoices.INFRASTRUCTURE,
            quantity=3, gpus_per_server=0, server_device_type=DeviceType.objects.get(slug="storage-server-200g"),
        )
        nic = PlanServerNIC.objects.create(
            server_class=server, nic_id="nic-fe",
            module_type=ModuleType.objects.get(manufacturer__name="Supermicro", model="GPU-NVDPU-BA3220-C"),
        )
        leaf = PlanSwitchClass.objects.create(
            plan=plan, switch_class_id="lab-leaf", fabric_name="frontend", uplink_ports_per_switch=0,
            hedgehog_role=HedgehogRoleChoices.SERVER_LEAF,
            device_type_extension=DeviceTypeExtension.objects.get(device_type__slug="celestica-ds5000"),
        )
        zone = SwitchPortZone.objects.create(
            switch_class=leaf, zone_name="downlinks", zone_type=PortZoneTypeChoices.SERVER,
            port_spec="1-2", breakout_option=BreakoutOption.objects.get(breakout_id="4x200g"),
        )
        PlanServerConnection.objects.create(
            server_class=server, connection_id="frontend", nic=nic, port_index=0,
            ports_per_connection=1, hedgehog_conn_type=ConnectionTypeChoices.UNBUNDLED,
            distribution=ConnectionDistributionChoices.SAME_SWITCH, target_zone=zone, speed=200,
        )
        recalculate = reverse("plugins:netbox_hedgehog:topologyplan_recalculate", args=[plan.pk])
        self.assertEqual(self.client.post(recalculate, follow=True).status_code, 200)
        leaf.refresh_from_db()
        self.assertEqual(leaf.calculated_quantity, 1)
        DeviceGenerator(plan).generate_all()
        inventory = []
        for cable in Cable.objects.filter(custom_field_data__hedgehog_plan_id=str(plan.pk)):
            a, = cable.a_terminations
            b, = cable.b_terminations
            inventory.append((f"{a.device.name}/{a.name}", f"{b.device.name}/{b.name}"))
        self.assertCountEqual(inventory, [
            (f"lab-server-{i:03d}/nic-fe-port0", f"lab-leaf-01/E1/1/{i}") for i in range(1, 4)
        ])

        response = self.client.get(reverse("plugins:netbox_hedgehog:topologyplan_export", args=[plan.pk]))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn("attachment", response["Content-Disposition"])
        docs = [doc for doc in yaml.safe_load_all(response.content) if doc]
        switches = [doc for doc in docs if doc["kind"] == "Switch"]
        self.assertEqual([(s["metadata"]["name"], s["spec"]["profile"]) for s in switches],
                         [("lab-leaf-01", "celestica-ds5000")])
        links = [doc["spec"]["unbundled"]["link"] for doc in docs if doc["kind"] == "Connection"]
        self.assertCountEqual([(link["server"]["port"], link["switch"]["port"]) for link in links], inventory)


class YAMLExportTestBase(TestCase):
    """Shared fixtures for YAML export tests (reuses patterns from test_interface_reuse.py)."""

    @classmethod
    def setUpTestData(cls):
        """Create test user and reusable reference data"""
        cls.user = User.objects.create_user(
            username='testuser',
            password='testpass123',
            is_staff=True,
            is_superuser=True
        )

        # Create manufacturer and device types
        cls.manufacturer, _ = Manufacturer.objects.get_or_create(
            name='Celestica',
            defaults={'slug': 'celestica'}
        )

        # Server device type with interface templates
        cls.server_type, _ = DeviceType.objects.get_or_create(
            manufacturer=cls.manufacturer,
            model='GPU-Server',
            defaults={'slug': 'gpu-server'}
        )

        # Create interface templates on server type
        cls.eth0_template, _ = InterfaceTemplate.objects.get_or_create(
            device_type=cls.server_type,
            name='enp1s0f0',
            defaults={'type': '200gbase-x-qsfp56'}
        )
        cls.eth1_template, _ = InterfaceTemplate.objects.get_or_create(
            device_type=cls.server_type,
            name='enp1s0f1',
            defaults={'type': '200gbase-x-qsfp56'}
        )

        # Switch device type
        cls.switch_type, _ = DeviceType.objects.get_or_create(
            manufacturer=cls.manufacturer,
            model='DS5000',
            defaults={'slug': 'ds5000'}
        )

        # Create device type extension with breakout support
        cls.device_ext, _ = DeviceTypeExtension.objects.update_or_create(
            device_type=cls.switch_type,
            defaults={
                'mclag_capable': False,
                'hedgehog_roles': ['server-leaf'],
                'native_speed': 800,
                'supported_breakouts': ['1x800g', '2x400g', '4x200g', '8x100g'],  # List, not string
                'uplink_ports': 0,
                'hedgehog_profile_name': 'test-switch-profile',
            }
        )

        # Create breakout options
        cls.breakout_4x200, _ = BreakoutOption.objects.get_or_create(
            breakout_id='4x200g',
            defaults={
                'from_speed': 800,
                'logical_ports': 4,
                'logical_speed': 200,
            }
        )
        cls.breakout_2x400, _ = BreakoutOption.objects.get_or_create(
            breakout_id='2x400g',
            defaults={
                'from_speed': 800,
                'logical_ports': 2,
                'logical_speed': 400,
            }
        )
        cls.breakout_1x800, _ = BreakoutOption.objects.get_or_create(
            breakout_id='1x800g',
            defaults={
                'from_speed': 800,
                'logical_ports': 1,
                'logical_speed': 800,
            }
        )

        # Create device roles (use correct slugs)
        cls.server_role, _ = DeviceRole.objects.get_or_create(
            name='Server',
            defaults={'slug': 'server', 'color': 'blue'}
        )
        cls.leaf_role, _ = DeviceRole.objects.get_or_create(
            name='Leaf Switch',
            defaults={'slug': 'leaf', 'color': 'green'}
        )

        # Create site
        cls.site, _ = Site.objects.get_or_create(
            name='Test Site',
            defaults={'slug': 'test-site'}
        )

        # Create NIC ModuleType for NIC modeling (DIET-173 Phase 5)
        nvidia, _ = Manufacturer.objects.get_or_create(name='NVIDIA', defaults={'slug': 'nvidia'})
        cls.nic_module_type, created = ModuleType.objects.get_or_create(
            manufacturer=nvidia,
            model='BlueField-3 BF3220'
        )
        if created:
            InterfaceTemplate.objects.create(
                module_type=cls.nic_module_type,
                name='p0',
                type='other'
            )
            InterfaceTemplate.objects.create(
                module_type=cls.nic_module_type,
                name='p1',
                type='other'
            )


class YAMLExportPreconditionTestCase(YAMLExportTestBase):
    """
    Test YAML export precondition validation (DIET-139)

    YAML export must fail fast with clear errors when:
    - Device generation has not been run
    - Generation status is not GENERATED
    - No devices exist in inventory
    - No cables exist in inventory
    """

    def setUp(self):
        """Login before each test"""
        self.client = Client()
        self.client.login(username='testuser', password='testpass123')

    def test_export_before_generation_fails(self):
        """
        Test 6 (Spec): Export before device generation raises ValidationError

        Expected error: "Device generation has not been run for this plan."
        """
        # Create plan WITHOUT running device generation
        plan = TopologyPlan.objects.create(
            name='Plan Without Generation',
            created_by=self.user
        )

        url = reverse('plugins:netbox_hedgehog:topologyplan_export', args=[plan.pk])
        response = self.client.get(url)

        # Should return 400 Bad Request (not 500)
        self.assertEqual(response.status_code, 400,
                        "Export before generation should return 400 Bad Request")

        # Check error message content
        response_text = response.content.decode('utf-8')
        self.assertIn('Device generation has not been run', response_text,
                     "Error message should mention generation not run")

    def test_export_with_incomplete_generation_fails(self):
        """
        Test 7 (Spec): Export when generation status != GENERATED fails

        Expected error: "Device generation status is {status}.
                        Complete device generation before exporting."
        """
        # Create plan with generation state but status != GENERATED
        plan = TopologyPlan.objects.create(
            name='Plan With Incomplete Generation',
            created_by=self.user
        )

        # Create generation state with IN_PROGRESS status
        GenerationState.objects.create(
            plan=plan,
            status=GenerationStatusChoices.IN_PROGRESS,
            device_count=0,
            interface_count=0,
            cable_count=0,
            snapshot={}  # Empty snapshot for test
        )

        url = reverse('plugins:netbox_hedgehog:topologyplan_export', args=[plan.pk])
        response = self.client.get(url)

        # Should return 400 Bad Request
        self.assertEqual(response.status_code, 400,
                        "Export with incomplete generation should return 400")

        # Check error message
        response_text = response.content.decode('utf-8')
        self.assertIn('Device generation status is', response_text,
                     "Error message should mention generation status")
        self.assertIn('in_progress', response_text.lower(),
                     "Error message should show actual status")

    def test_export_with_no_devices_fails(self):
        """
        Test 8 (Spec): Export when devices were deleted raises ValidationError

        Expected error: "No devices found in NetBox inventory for this plan."
        """
        # Create plan with GENERATED status but no actual devices
        plan = TopologyPlan.objects.create(
            name='Plan With No Devices',
            created_by=self.user
        )

        GenerationState.objects.create(
            plan=plan,
            status=GenerationStatusChoices.GENERATED,
            device_count=0,  # Claims 0 devices
            interface_count=0,
            cable_count=0,
            snapshot={}  # Empty snapshot for test
        )

        url = reverse('plugins:netbox_hedgehog:topologyplan_export', args=[plan.pk])
        response = self.client.get(url)

        # Should return 400 Bad Request
        self.assertEqual(response.status_code, 400,
                        "Export with no devices should return 400")

        # Check error message
        response_text = response.content.decode('utf-8')
        self.assertIn('No devices found', response_text,
                     "Error message should mention no devices found")

    def test_export_with_no_cables_fails(self):
        """
        Test (Additional): Export when cables missing raises ValidationError

        Expected error: "No cables found in NetBox inventory for this plan.
                        Device generation may have failed."
        """
        # Create plan with devices but no cables (incomplete generation)
        plan = TopologyPlan.objects.create(
            name='Plan With No Cables',
            created_by=self.user
        )

        GenerationState.objects.create(
            plan=plan,
            status=GenerationStatusChoices.GENERATED,
            device_count=1,
            interface_count=2,
            cable_count=0,  # No cables!
            snapshot={}  # Empty snapshot for test
        )

        # Create a device to pass device count check
        Device.objects.create(
            name='test-device',
            device_type=self.server_type,
            role=self.server_role,
            site=self.site,
            custom_field_data={'hedgehog_plan_id': str(plan.pk)}
        )

        url = reverse('plugins:netbox_hedgehog:topologyplan_export', args=[plan.pk])
        response = self.client.get(url)

        # Should return 400 Bad Request
        self.assertEqual(response.status_code, 400,
                        "Export with no cables should return 400")

        # Check error message
        response_text = response.content.decode('utf-8')
        self.assertIn('No cables found', response_text,
                     "Error message should mention no cables found")


class YAMLExportCableValidationTestCase(YAMLExportTestBase):
    """
    Test YAML export cable validation (DIET-139)

    YAML export must validate cable topology and reject:
    - Cables with missing terminations
    - Cables with multiple terminations on one side
    - Server-to-server connections
    - Invalid device role combinations
    """

    def setUp(self):
        """Create fresh plan and devices for each test"""
        self.client = Client()
        self.client.login(username='testuser', password='testpass123')

        # Create plan
        self.plan = TopologyPlan.objects.create(
            name='Cable Validation Test Plan',
            created_by=self.user
        )

        # Create generation state (GENERATED)
        GenerationState.objects.create(
            plan=self.plan,
            status=GenerationStatusChoices.GENERATED,
            device_count=2,
            interface_count=4,
            cable_count=1,
            snapshot={}  # Empty snapshot for test
        )

        # Create test devices
        self.server1 = Device.objects.create(
            name='test-server-001',
            device_type=self.server_type,
            role=self.server_role,
            site=self.site,
            custom_field_data={'hedgehog_plan_id': str(self.plan.pk)}
        )
        self.server2 = Device.objects.create(
            name='test-server-002',
            device_type=self.server_type,
            role=self.server_role,
            site=self.site,
            custom_field_data={'hedgehog_plan_id': str(self.plan.pk)}
        )
        self.switch1 = Device.objects.create(
            name='test-leaf-01',
            device_type=self.switch_type,
            role=self.leaf_role,
            site=self.site,
            custom_field_data={'hedgehog_plan_id': str(self.plan.pk)}
        )

    def test_multiple_terminations_on_one_side_fails(self):
        """
        Test 10 (Spec): Cable with multiple terminations on one side raises ValidationError

        Expected error: "Cable {id} has multiple terminations on one side.
                        Single-termination cables only."
        """
        # Create interfaces with unique names
        iface1 = Interface.objects.create(
            device=self.switch1,
            name='test-port-multi-1',
            type='100gbase-x-qsfp28'
        )
        iface2 = Interface.objects.create(
            device=self.switch1,
            name='test-port-multi-2',
            type='100gbase-x-qsfp28'
        )
        iface3 = Interface.objects.create(
            device=self.server1,
            name='test-port-multi-3',
            type='100gbase-x-qsfp28'
        )

        # Create cable with multiple terminations on A side (NetBox 4.x API)
        cable = Cable(
            a_terminations=[iface1, iface2],  # Two interfaces on A side
            b_terminations=[iface3],  # One on B side
        )
        cable.custom_field_data = {'hedgehog_plan_id': str(self.plan.pk)}
        cable.save()

        url = reverse('plugins:netbox_hedgehog:topologyplan_export', args=[self.plan.pk])
        response = self.client.get(url)

        # Should return 400 Bad Request
        self.assertEqual(response.status_code, 400,
                        "Export with multi-termination cable should return 400")

        # Check error message
        response_text = response.content.decode('utf-8')
        self.assertIn('multiple terminations', response_text.lower(),
                     "Error message should mention multiple terminations")

    def test_server_to_server_connection_fails(self):
        """
        Test 11 (Spec): Cable connecting two servers raises ValidationError

        Expected error: "Cable {id}: Server-to-server connections are not supported.
                        Expected server↔switch or switch↔switch."
        """
        # Create interfaces on both servers (use unique names per device)
        iface1 = Interface.objects.create(
            device=self.server1,
            name='test-port-s2s-1',
            type='100gbase-x-qsfp28'
        )
        iface2 = Interface.objects.create(
            device=self.server2,
            name='test-port-s2s-2',
            type='100gbase-x-qsfp28'
        )

        # Create cable connecting two servers (NetBox 4.x API)
        cable = Cable(
            a_terminations=[iface1],
            b_terminations=[iface2],
        )
        cable.custom_field_data = {'hedgehog_plan_id': str(self.plan.pk)}
        cable.save()

        url = reverse('plugins:netbox_hedgehog:topologyplan_export', args=[self.plan.pk])
        response = self.client.get(url)

        # Should return 400 Bad Request
        self.assertEqual(response.status_code, 400,
                        "Server-to-server cable should return 400")

        # Check error message
        response_text = response.content.decode('utf-8')
        self.assertIn('server-to-server', response_text.lower(),
                     "Error message should mention server-to-server not supported")


class YAMLExportBreakoutNamingTestCase(YAMLExportTestBase):
    """
    Test YAML export produces correct port names with breakout suffixes (DIET-139)

    This is the CRITICAL correctness test validating:
    - YAML switch ports match NetBox Interface.name exactly
    - Breakout suffixes are included (E1/x/y format, not E1/x)
    - Port names are read from inventory, not regenerated
    """

    def setUp(self):
        """Create plan and run device generation for each test"""
        self.client = Client()
        self.client.login(username='testuser', password='testpass123')

        # Create plan with breakout configuration
        self.plan = TopologyPlan.objects.create(
            name='Breakout Test Plan',
            created_by=self.user
        )

        # Create server class (2 servers) - use server_device_type, not device_type
        self.server_class = PlanServerClass.objects.create(
            plan=self.plan,
            server_class_id='test-gpu',
            server_device_type=self.server_type,  # FK to DeviceType
            category=ServerClassCategoryChoices.GPU,
            quantity=2,
            gpus_per_server=8
        )

        # Create switch class (leaf) - use device_type_extension
        self.switch_class = PlanSwitchClass.objects.create(
            plan=self.plan,
            switch_class_id='test-leaf',
            fabric=FabricTypeChoices.FRONTEND,
            hedgehog_role=HedgehogRoleChoices.SERVER_LEAF,
            device_type_extension=self.device_ext,  # FK to DeviceTypeExtension
            uplink_ports_per_switch=0,
            mclag_pair=False,
            calculated_quantity=1,
            override_quantity=1  # Force 1 switch
        )

        # Create port zone with 4x200G breakout - use BreakoutOption instance
        self.zone = SwitchPortZone.objects.create(
            switch_class=self.switch_class,
            zone_name='server',
            zone_type=PortZoneTypeChoices.SERVER,
            port_spec='1-48',
            breakout_option=self.breakout_4x200,  # FK to BreakoutOption
            allocation_strategy=AllocationStrategyChoices.SEQUENTIAL,
            priority=100
        )
        SwitchPortZone.objects.create(
            switch_class=self.switch_class,
            zone_name='uplink',
            zone_type=PortZoneTypeChoices.UPLINK,
            port_spec='49-50',
            breakout_option=self.breakout_1x800,
            allocation_strategy=AllocationStrategyChoices.SEQUENTIAL,
            priority=200
        )

        # Create NIC for server connection (DIET-294 NIC FK)
        self.nic, _ = PlanServerNIC.objects.get_or_create(
            server_class=self.server_class,
            nic_id='nic-test',
            defaults={'module_type': self.nic_module_type},
        )

        # Create server connection - use NIC modeling fields (DIET-294 NIC FK)
        self.connection = PlanServerConnection.objects.create(
            server_class=self.server_class,
            connection_id='frontend',
            nic=self.nic,
            port_index=0,  # Required (DIET-173 Phase 5)
            ports_per_connection=2,  # Correct field name
            hedgehog_conn_type=ConnectionTypeChoices.UNBUNDLED,  # Correct field name
            distribution=ConnectionDistributionChoices.SAME_SWITCH,
            target_zone=self.zone,
            speed=200,
        )

        # Run device generation to create actual NetBox inventory
        generator = DeviceGenerator(plan=self.plan, site=self.site)
        generator.generate_all()

    def test_yaml_includes_breakout_suffixes(self):
        """
        Test 1 (Spec): YAML export must include breakout suffixes (E1/x/y) in port names

        Expected: Switch ports like 'fe-gpu-leaf-01/E1/1/1', NOT 'fe-gpu-leaf-01/E1/1'
        """
        url = reverse('plugins:netbox_hedgehog:topologyplan_export', args=[self.plan.pk])
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200,
                        "YAML export should succeed after device generation")

        # Parse YAML
        content = response.content.decode('utf-8')
        documents = list(yaml.safe_load_all(content))
        connection_crds = [doc for doc in documents if doc and doc.get('kind') == 'Connection']

        # Extract switch port names
        switch_ports = []
        for crd in connection_crds:
            spec = crd.get('spec', {})
            if 'unbundled' in spec:
                link = spec['unbundled'].get('link', {})
                switch_port = link.get('switch', {}).get('port', '')
                if switch_port:
                    switch_ports.append(switch_port)

        # Verify at least some ports have breakout suffixes
        breakout_ports = [p for p in switch_ports if p.count('/') >= 2]  # E1/x/y format
        self.assertGreater(len(breakout_ports), 0,
                          "YAML should contain ports with breakout suffixes (E1/x/y format)")

        # Verify NO ports are missing breakout suffix when breakout is configured
        # With 4x200G breakout, all ports should be E1/x/y (3 slashes total including device name)
        for port in switch_ports:
            port_parts = port.split('/')
            # Format: device-name/E1/physical/lane
            self.assertEqual(len(port_parts), 4,
                           f"Port {port} should have breakout suffix (format: device/E1/physical/lane)")

    def test_yaml_port_names_match_netbox_inventory(self):
        """
        Test 2 (Spec): YAML export port names must exactly match NetBox Interface.name

        This is the authoritative test: YAML reads from inventory, not regenerates.
        """
        # First, get interfaces from NetBox inventory
        switch_device = Device.objects.filter(
            custom_field_data__hedgehog_plan_id=str(self.plan.pk),
            role__slug='leaf'
        ).first()

        self.assertIsNotNone(switch_device,
                            "Device generation should have created a leaf switch")

        # Get all switch interface names from NetBox
        netbox_interface_names = set(
            switch_device.interfaces.values_list('name', flat=True)
        )

        # Export YAML
        url = reverse('plugins:netbox_hedgehog:topologyplan_export', args=[self.plan.pk])
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)

        # Parse YAML
        content = response.content.decode('utf-8')
        documents = list(yaml.safe_load_all(content))
        connection_crds = [doc for doc in documents if doc and doc.get('kind') == 'Connection']

        # Extract switch port names from YAML (strip device name prefix)
        yaml_port_names = set()
        for crd in connection_crds:
            spec = crd.get('spec', {})
            if 'unbundled' in spec:
                link = spec['unbundled'].get('link', {})
                switch_port = link.get('switch', {}).get('port', '')
                if switch_port:
                    # Extract just the interface name (after device name)
                    # Format: device-name/E1/x/y -> E1/x/y
                    port_name = '/'.join(switch_port.split('/')[1:])
                    yaml_port_names.add(port_name)

        # Verify all YAML ports exist in NetBox inventory
        for yaml_port in yaml_port_names:
            self.assertIn(yaml_port, netbox_interface_names,
                         f"YAML port {yaml_port} not found in NetBox interfaces. "
                         f"YAML should read from inventory, not regenerate names.")

    def test_switch_crd_includes_port_configuration(self):
        """Switch CRD portBreakouts uses E1/<port> keys for all ports (DIET-226).

        hhfab schema requires 'E1/<port>' keys in portBreakouts for all ports
        (both multi-lane breakouts and native 1x). portSpeeds and portAutoNegs
        are not emitted; hhfab derives speeds from portBreakouts.
        """
        url = reverse('plugins:netbox_hedgehog:topologyplan_export', args=[self.plan.pk])
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200,
                        "YAML export should succeed after device generation")

        documents = list(yaml.safe_load_all(response.content.decode('utf-8')))
        switch_docs = [
            doc for doc in documents
            if doc and doc.get('kind') == 'Switch'
        ]
        self.assertTrue(switch_docs, "Expected Switch CRDs in export output")

        spec = switch_docs[0].get('spec', {})
        port_breakouts = spec.get('portBreakouts', {})

        # Breakout ports use 'E1/<port>' key format with uppercase 'G' (DIET-226)
        self.assertEqual(port_breakouts.get('E1/1'), '4x200G',
                         "4x200G breakout port must use E1/<port> key with uppercase G")

        # 1x native-speed ports also use 'E1/<port>' key in portBreakouts
        self.assertEqual(port_breakouts.get('E1/49'), '1x800G',
                         "1x native port must appear in portBreakouts with E1/<port> key and uppercase G")

        # Bare-number keys must not be present
        self.assertNotIn('1', port_breakouts,
                         "portBreakouts must not use bare port numbers as keys")
        self.assertNotIn('49', port_breakouts,
                         "portBreakouts must not use bare port numbers as keys")

        # portSpeeds and portAutoNegs are not emitted (hhfab does not use them)
        self.assertNotIn('portSpeeds', spec,
                         "portSpeeds must not be emitted; hhfab derives speeds from portBreakouts")
        self.assertNotIn('portAutoNegs', spec,
                         "portAutoNegs must not be emitted; hhfab derives auto-neg from portBreakouts")

    def test_yaml_export_does_not_mutate_plan(self):
        """
        Test 5 (Spec): YAML export is read-only and does not modify the plan

        Validates that export does NOT call update_plan_calculations()
        """
        # Capture plan updated timestamp before export
        self.plan.refresh_from_db()
        original_updated = self.plan.last_updated

        # Export YAML
        url = reverse('plugins:netbox_hedgehog:topologyplan_export', args=[self.plan.pk])
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200,
                        "YAML export should succeed")

        # Verify plan was not mutated
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.last_updated, original_updated,
                        "YAML export should not modify plan.last_updated timestamp. "
                        "Export must be read-only (no update_plan_calculations call).")


class YAMLExportFabricSchemaTestCase(YAMLExportTestBase):
    """
    Test YAML export fabric connection schema (DIET-139)

    Validates that switch-to-switch connections use correct Hedgehog schema:
    - fabric.links array with separate switch entries (not a/b keys)
    - Deterministic ordering (leaf/border before spine)
    """

    def setUp(self):
        """Create plan with fabric (switch-to-switch) connections"""
        self.client = Client()
        self.client.login(username='testuser', password='testpass123')

        # Create plan
        self.plan = TopologyPlan.objects.create(
            name='Fabric Schema Test Plan',
            created_by=self.user
        )

        # Create two leaf switches
        self.leaf1 = Device.objects.create(
            name='test-leaf-01',
            device_type=self.switch_type,
            role=self.leaf_role,
            site=self.site,
            custom_field_data={'hedgehog_plan_id': str(self.plan.pk)}
        )
        self.leaf2 = Device.objects.create(
            name='test-leaf-02',
            device_type=self.switch_type,
            role=self.leaf_role,
            site=self.site,
            custom_field_data={'hedgehog_plan_id': str(self.plan.pk)}
        )

        # Create spine switch
        spine_role, _ = DeviceRole.objects.get_or_create(
            name='Spine Switch',
            defaults={'slug': 'spine', 'color': 'red'}
        )
        self.spine = Device.objects.create(
            name='test-spine-01',
            device_type=self.switch_type,
            role=spine_role,
            site=self.site,
            custom_field_data={'hedgehog_plan_id': str(self.plan.pk)}
        )

        # Create generation state
        GenerationState.objects.create(
            plan=self.plan,
            status=GenerationStatusChoices.GENERATED,
            device_count=3,
            interface_count=4,
            cable_count=2,
            snapshot={}
        )

        # Create interfaces
        self.leaf1_iface = Interface.objects.create(
            device=self.leaf1,
            name='E1/64/1',  # Uplink with breakout
            type='100gbase-x-qsfp28'
        )
        self.spine_iface1 = Interface.objects.create(
            device=self.spine,
            name='E1/1/1',  # Downlink with breakout
            type='100gbase-x-qsfp28'
        )
        self.leaf2_iface = Interface.objects.create(
            device=self.leaf2,
            name='E1/64/1',
            type='100gbase-x-qsfp28'
        )
        self.spine_iface2 = Interface.objects.create(
            device=self.spine,
            name='E1/1/2',
            type='100gbase-x-qsfp28'
        )

        # Create fabric cables (leaf-to-spine)
        cable1 = Cable(
            a_terminations=[self.leaf1_iface],
            b_terminations=[self.spine_iface1],
        )
        cable1.custom_field_data = {'hedgehog_plan_id': str(self.plan.pk)}
        cable1.save()

        cable2 = Cable(
            a_terminations=[self.leaf2_iface],
            b_terminations=[self.spine_iface2],
        )
        cable2.custom_field_data = {'hedgehog_plan_id': str(self.plan.pk)}
        cable2.save()

    def test_fabric_connections_use_leaf_spine_schema(self):
        """
        Test: Fabric connections must use 'leaf'/'spine' entries, not 'switch' or 'a'/'b'

        Critical schema validation to ensure Hedgehog hhfab compatibility.
        Fabric links MUST be in this format (per real-world customer examples):
          fabric:
            links:
              - leaf: { port: ... }
                spine: { port: ... }

        NOT these formats (invalid):
          - switch/switch format
          - a/b format
        """
        url = reverse('plugins:netbox_hedgehog:topologyplan_export', args=[self.plan.pk])
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200,
                        "YAML export should succeed with fabric connections")

        # Parse YAML
        content = response.content.decode('utf-8')
        documents = list(yaml.safe_load_all(content))
        fabric_crds = [doc for doc in documents if doc and doc.get('kind') == 'Connection'
                       and 'fabric' in doc.get('spec', {})]

        self.assertGreater(len(fabric_crds), 0,
                          "Should have at least one fabric connection")

        # Validate each fabric CRD
        for crd in fabric_crds:
            fabric_spec = crd['spec']['fabric']

            # Assert 'links' array exists
            self.assertIn('links', fabric_spec,
                         "Fabric spec must have 'links' array")

            links = fabric_spec['links']
            self.assertGreaterEqual(len(links), 1,
                                   "Fabric connection should have at least 1 link")

            # CRITICAL: Each link must have 'leaf' and 'spine' keys
            for i, link in enumerate(links):
                # Must have leaf and spine
                self.assertIn('leaf', link,
                             f"Link {i} must have 'leaf' key")
                self.assertIn('spine', link,
                             f"Link {i} must have 'spine' key")

                # Must NOT have invalid keys
                self.assertNotIn('switch', link,
                               f"Link {i} must NOT have 'switch' key (use 'leaf'/'spine')")
                self.assertNotIn('a', link,
                               f"Link {i} must NOT have 'a' key (use 'leaf'/'spine')")
                self.assertNotIn('b', link,
                               f"Link {i} must NOT have 'b' key (use 'leaf'/'spine')")

                # Assert leaf and spine have port fields
                self.assertIn('port', link['leaf'],
                             f"Link {i} leaf must have 'port' field")
                self.assertIn('port', link['spine'],
                             f"Link {i} spine must have 'port' field")

                # Verify port format: device-name/interface-name
                leaf_port = link['leaf']['port']
                spine_port = link['spine']['port']
                self.assertIn('/', leaf_port,
                             f"Leaf port {leaf_port} should be in device/interface format")
                self.assertIn('/', spine_port,
                             f"Spine port {spine_port} should be in device/interface format")

    def test_fabric_connections_include_breakout_suffixes(self):
        """
        Test: Fabric connection ports include breakout suffixes (E1/x/y)

        Uplink ports should show breakout format like E1/64/1
        """
        url = reverse('plugins:netbox_hedgehog:topologyplan_export', args=[self.plan.pk])
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)

        # Parse YAML
        content = response.content.decode('utf-8')
        documents = list(yaml.safe_load_all(content))
        fabric_crds = [doc for doc in documents if doc and doc.get('kind') == 'Connection'
                       and 'fabric' in doc.get('spec', {})]

        # Collect all ports from fabric connections
        fabric_ports = []
        for crd in fabric_crds:
            links = crd['spec']['fabric']['links']
            for link in links:
                # Extract ports from leaf and spine
                leaf_port = link['leaf']['port']
                spine_port = link['spine']['port']

                # Extract interface names (after device name)
                leaf_iface = '/'.join(leaf_port.split('/')[1:])
                spine_iface = '/'.join(spine_port.split('/')[1:])

                fabric_ports.extend([leaf_iface, spine_iface])

        # Verify at least some have breakout suffixes (E1/x/y format)
        breakout_ports = [p for p in fabric_ports if p.count('/') >= 2]
        self.assertGreater(len(breakout_ports), 0,
                          "Fabric uplinks should include breakout suffixes (E1/x/y)")


class YAMLExportUnbundledUniquenessTestCase(YAMLExportTestBase):
    """
    Test unbundled Connection CRD name uniqueness (DIET-139)

    Validates that multiple server ports to the same switch generate unique CRD names.
    Critical: K8s will reject duplicate metadata.name values.
    """

    def setUp(self):
        """Create plan with server having multiple ports to same switch"""
        self.client = Client()
        self.client.login(username='testuser', password='testpass123')

        # Create plan
        self.plan = TopologyPlan.objects.create(
            name='Unbundled Uniqueness Test Plan',
            created_by=self.user
        )

        # Create server
        self.server = Device.objects.create(
            name='test-server-01',
            device_type=self.server_type,
            role=self.server_role,
            site=self.site,
            custom_field_data={'hedgehog_plan_id': str(self.plan.pk)}
        )

        # Create switch
        self.switch = Device.objects.create(
            name='test-leaf-01',
            device_type=self.switch_type,
            role=self.leaf_role,
            site=self.site,
            custom_field_data={'hedgehog_plan_id': str(self.plan.pk)}
        )

        # Create generation state
        GenerationState.objects.create(
            plan=self.plan,
            status=GenerationStatusChoices.GENERATED,
            device_count=2,
            interface_count=4,
            cable_count=2,
            snapshot={}
        )

        # Create TWO interfaces on server connecting to SAME switch (use unique names)
        self.server_iface1 = Interface.objects.create(
            device=self.server,
            name='test-nic-unique-0',
            type='100gbase-x-qsfp28'
        )
        self.server_iface2 = Interface.objects.create(
            device=self.server,
            name='test-nic-unique-1',
            type='100gbase-x-qsfp28'
        )

        # Create corresponding switch interfaces (use unique names)
        self.switch_iface1 = Interface.objects.create(
            device=self.switch,
            name='test-port-unique-0',
            type='100gbase-x-qsfp28'
        )
        self.switch_iface2 = Interface.objects.create(
            device=self.switch,
            name='test-port-unique-1',
            type='100gbase-x-qsfp28'
        )

        # Create TWO cables from same server to same switch
        cable1 = Cable(
            a_terminations=[self.server_iface1],
            b_terminations=[self.switch_iface1],
        )
        cable1.custom_field_data = {'hedgehog_plan_id': str(self.plan.pk)}
        cable1.save()

        cable2 = Cable(
            a_terminations=[self.server_iface2],
            b_terminations=[self.switch_iface2],
        )
        cable2.custom_field_data = {'hedgehog_plan_id': str(self.plan.pk)}
        cable2.save()

    def test_unbundled_crd_names_are_unique(self):
        """
        Test: Multiple server ports to same switch must generate unique CRD names

        Critical: K8s will reject duplicate metadata.name or use last-write-wins.
        CRD name MUST include server interface name to disambiguate.

        Expected format: {server-name}-{server-interface}--unbundled--{switch-name}
        Example: server-01-enp1s0f0--unbundled--leaf-01
        """
        url = reverse('plugins:netbox_hedgehog:topologyplan_export', args=[self.plan.pk])
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200,
                        "YAML export should succeed")

        # Parse YAML
        content = response.content.decode('utf-8')
        documents = list(yaml.safe_load_all(content))
        unbundled_crds = [doc for doc in documents if doc and doc.get('kind') == 'Connection'
                          and 'unbundled' in doc.get('spec', {})]

        # Should have 2 unbundled connections (one per cable)
        self.assertEqual(len(unbundled_crds), 2,
                        "Should have 2 unbundled connections (one per server port)")

        # Extract CRD names
        crd_names = [crd['metadata']['name'] for crd in unbundled_crds]

        # CRITICAL: Names must be unique
        self.assertEqual(len(crd_names), len(set(crd_names)),
                        f"CRD names must be unique, but got duplicates: {crd_names}")

        # Verify names include server interface name for disambiguation
        for crd in unbundled_crds:
            name = crd['metadata']['name']
            server_port = crd['spec']['unbundled']['link']['server']['port']

            # Extract server interface name from port (format: server-name/interface-name)
            server_iface_name = server_port.split('/')[-1]

            # CRD name must include the server interface name
            self.assertIn(server_iface_name, name,
                         f"CRD name '{name}' must include server interface '{server_iface_name}' "
                         f"to ensure uniqueness when multiple ports connect to same switch")


class IndependentBondExportTestCase(YAMLExportTestBase):
    """DIET-810: independent declarations must survive inventory and download."""

    def setUp(self):
        self.client.force_login(self.user)
        self.device_ext.hedgehog_profile_name = 'celestica-ds5000'
        self.device_ext.save()
        self.plan = TopologyPlan.objects.create(name='Independent bonds', created_by=self.user)
        self.server = PlanServerClass.objects.create(
            plan=self.plan, server_class_id='server', category=ServerClassCategoryChoices.GPU,
            quantity=1, gpus_per_server=0, server_device_type=self.server_type,
        )
        self.leaf = PlanSwitchClass.objects.create(
            plan=self.plan, switch_class_id='leaf', fabric=FabricTypeChoices.FRONTEND,
            hedgehog_role=HedgehogRoleChoices.SERVER_LEAF, device_type_extension=self.device_ext,
            uplink_ports_per_switch=0, calculated_quantity=None,
        )
        self.zone = SwitchPortZone.objects.create(
            switch_class=self.leaf, zone_name='server', zone_type=PortZoneTypeChoices.SERVER,
            port_spec='1-48', breakout_option=self.breakout_4x200,
            allocation_strategy=AllocationStrategyChoices.SEQUENTIAL,
        )

    def _declare(self, ids=('group-0', 'group-1'), kind=ConnectionTypeChoices.BUNDLED):
        for index, connection_id in enumerate(ids):
            nic = PlanServerNIC.objects.create(
                server_class=self.server, nic_id=f'nic{index}', module_type=self.nic_module_type,
            )
            connection = PlanServerConnection(
                server_class=self.server, connection_id=connection_id, nic=nic,
                ports_per_connection=2, hedgehog_conn_type=kind, speed=200,
                distribution=ConnectionDistributionChoices.SAME_SWITCH, target_zone=self.zone,
            )
            connection.full_clean()
            connection.save()
        url = reverse('plugins:netbox_hedgehog:topologyplan_recalculate', args=[self.plan.pk])
        self.assertEqual(self.client.post(url, follow=True).status_code, 200)
        self.leaf.refresh_from_db()
        self.assertEqual(self.leaf.calculated_quantity, 1)

    def _generate_and_download(self):
        DeviceGenerator(self.plan).generate_all()
        url = reverse('plugins:netbox_hedgehog:topologyplan_export', args=[self.plan.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn('attachment', response['Content-Disposition'])
        return response.content.decode()

    @staticmethod
    def _connections(content):
        return [doc for doc in yaml.safe_load_all(content) if doc and doc['kind'] == 'Connection']

    def _bond_names(self):
        content = self._generate_and_download()
        expected = {}
        for cable in Cable.objects.filter(custom_field_data__hedgehog_plan_id=str(self.plan.pk)):
            self.assertEqual(cable.custom_field_data['hedgehog_conn_type'], 'bundled')
            server, = cable.a_terminations
            switch, = cable.b_terminations
            pair = (f'{server.device.name}/{server.name}', f'{switch.device.name}/{switch.name}')
            expected.setdefault(cable.custom_field_data['hedgehog_connection_id'], []).append(pair)

        ids = list(self.server.connections.values_list('connection_id', flat=True))
        self.assertCountEqual(expected, ids)
        for index, connection_id in enumerate(ids):
            self.assertCountEqual(expected[connection_id], [
                (f'server-001/nic{index}-p{port}', f'leaf-01/E1/1/{2 * index + port + 1}')
                for port in range(2)
            ])

        connections = self._connections(content)
        self.assertEqual(len(connections), len(ids))
        names = {}
        for doc in connections:
            self.assertEqual(set(doc['spec']), {'bundled'})
            pairs = [(link['server']['port'], link['switch']['port'])
                     for link in doc['spec']['bundled']['links']]
            name = doc['metadata']['name']
            self.assertEqual(doc['metadata']['namespace'], 'default')
            self.assertRegex(name, r'^[a-z0-9][a-z0-9-]*[a-z0-9]$')
            self.assertLessEqual(len(name), 62)
            names[tuple(sorted(pairs))] = name
        self.assertCountEqual(names, [tuple(sorted(pairs)) for pairs in expected.values()])
        self.assertEqual(len(set(names.values())), len(ids), names)
        return names

    def test_two_bonds_keep_their_endpoints_and_names_across_regeneration(self):
        self._declare()
        self.assertEqual(self._bond_names(), self._bond_names())

    def test_names_follow_connection_ids_when_inventory_order_is_reversed(self):
        self._declare()
        original = self._bond_names()
        # Swap the declarations on these two sets of cables. The first group
        # encountered by the exporter is now group-1, with different endpoints.
        for cable in Cable.objects.filter(custom_field_data__hedgehog_plan_id=str(self.plan.pk)):
            previous = cable.custom_field_data['hedgehog_connection_id']
            cable.custom_field_data['hedgehog_connection_id'] = (
                'group-1' if previous == 'group-0' else 'group-0'
            )
            cable.save()
        url = reverse('plugins:netbox_hedgehog:topologyplan_export', args=[self.plan.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        docs = self._connections(response.content)
        self.assertEqual(len(docs), 2)
        for doc in docs:
            links = doc['spec']['bundled']['links']
            pairs = tuple(sorted((link['server']['port'], link['switch']['port']) for link in links))
            self.assertIn(pairs, original)
            self.assertNotEqual(doc['metadata']['name'], original[pairs])
        self.assertCountEqual([doc['metadata']['name'] for doc in docs], original.values())

    def test_download_passes_native_validation_with_explicit_fabric(self):
        from netbox_hedgehog.services import hhfab
        from .test_hhfab_context_unit import FABRIC_YAML

        self._declare()
        content = self._generate_and_download()
        self.assertEqual(len(self._connections(content)), 2)
        success, stdout, stderr = hhfab.validate_yaml(content, fabric_yaml=FABRIC_YAML)
        self.assertTrue(success, stdout + stderr)

    def test_distinct_long_ids_that_normalize_identically(self):
        self._declare(('a' * 98 + '-b', 'a' * 98 + '_b'))
        self._bond_names()

    def test_single_bond_preserves_short_name(self):
        self._declare(('group-0',))
        self.assertEqual(list(self._bond_names().values()), ['server-001-bundled-leaf-01'])

    def test_unbundled_declarations_stay_separate(self):
        self._declare(kind=ConnectionTypeChoices.UNBUNDLED)
        docs = self._connections(self._generate_and_download())
        self.assertCountEqual([doc['metadata']['name'] for doc in docs], [
            f'server-001-nic{nic}-p{port}--unbundled--leaf-01'
            for nic in range(2) for port in range(2)
        ])
        for doc in docs:
            self.assertEqual(set(doc['spec']), {'unbundled'})


class YAMLExportRedundancyCRDsTestCase(YAMLExportTestBase):
    """Test MCLAG/ESLAG/bundled Connection CRDs and SwitchGroup export."""

    def setUp(self):
        self.client = Client()
        self.client.login(username='testuser', password='testpass123')

    def _create_generation_state(self, plan, device_count, interface_count, cable_count):
        GenerationState.objects.create(
            plan=plan,
            status=GenerationStatusChoices.GENERATED,
            device_count=device_count,
            interface_count=interface_count,
            cable_count=cable_count,
            snapshot={}
        )

    def _create_switch_device(self, plan, name, hedgehog_class, hedgehog_role='server-leaf',
                              hedgehog_fabric='frontend'):
        digits = ''.join([ch for ch in name if ch.isdigit()])
        mac_suffix = int(digits) if digits else 0
        return Device.objects.create(
            name=name,
            device_type=self.switch_type,
            role=self.leaf_role,
            site=self.site,
            custom_field_data={
                'hedgehog_plan_id': str(plan.pk),
                'hedgehog_class': hedgehog_class,
                'hedgehog_role': hedgehog_role,
                'hedgehog_fabric': hedgehog_fabric,
                'boot_mac': f"0c:20:12:ff:00:{mac_suffix:02x}",
            }
        )

    def _create_server_device(self, plan, name):
        return Device.objects.create(
            name=name,
            device_type=self.server_type,
            role=self.server_role,
            site=self.site,
            custom_field_data={'hedgehog_plan_id': str(plan.pk)}
        )

    def _create_interface(self, device, name):
        existing = Interface.objects.filter(device=device, name=name).first()
        if existing:
            return existing

        return Interface.objects.create(
            device=device,
            name=name,
            type='100gbase-x-qsfp28'
        )

    def _create_cable(self, plan, iface_a, iface_b, zone):
        cable = Cable(
            a_terminations=[iface_a],
            b_terminations=[iface_b],
        )
        cable.custom_field_data = {
            'hedgehog_plan_id': str(plan.pk),
            'hedgehog_zone': zone,
        }
        cable.save()
        return cable

    def test_export_generates_switchgroups_and_mclag_domain(self):
        """MCLAG SwitchGroups and mclag-domain connections render from inventory."""
        plan = TopologyPlan.objects.create(
            name='MCLAG Domain Export Plan',
            created_by=self.user
        )

        switch_class = PlanSwitchClass.objects.create(
            plan=plan,
            switch_class_id='leaf',
            fabric=FabricTypeChoices.FRONTEND,
            hedgehog_role=HedgehogRoleChoices.SERVER_LEAF,
            device_type_extension=self.device_ext,
            calculated_quantity=2,
            groups=['mclag-1'],
            redundancy_type='mclag',
            redundancy_group='mclag-1',
        )

        PlanMCLAGDomain.objects.create(
            plan=plan,
            domain_id='mclag-1',
            switch_class=switch_class,
            peer_link_count=2,
            session_link_count=2,
            peer_start_port=1,
            session_start_port=1,
            switch_group_name='mclag-1',
            redundancy_type='mclag',
        )

        leaf_01 = self._create_switch_device(plan, 'leaf-01', 'leaf')
        leaf_02 = self._create_switch_device(plan, 'leaf-02', 'leaf')

        # Session links (E1/1-2)
        for idx in (1, 2):
            a = self._create_interface(leaf_01, f'E1/{idx}')
            b = self._create_interface(leaf_02, f'E1/{idx}')
            self._create_cable(plan, a, b, zone=PortZoneTypeChoices.SESSION)

        # Peer links (E1/3-4)
        for idx in (3, 4):
            a = self._create_interface(leaf_01, f'E1/{idx}')
            b = self._create_interface(leaf_02, f'E1/{idx}')
            self._create_cable(plan, a, b, zone=PortZoneTypeChoices.PEER)

        self._create_generation_state(plan, device_count=2, interface_count=8, cable_count=4)

        url = reverse('plugins:netbox_hedgehog:topologyplan_export', args=[plan.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

        documents = list(yaml.safe_load_all(response.content.decode('utf-8')))
        switchgroups = [doc for doc in documents if doc and doc.get('kind') == 'SwitchGroup']
        self.assertEqual(len(switchgroups), 1)
        self.assertEqual(switchgroups[0]['metadata']['name'], 'mclag-1')
        self.assertEqual(switchgroups[0]['spec'], {})

        switch_docs = {
            doc['metadata']['name']: doc
            for doc in documents
            if doc and doc.get('kind') == 'Switch'
        }
        for leaf_name in ('leaf-01', 'leaf-02'):
            self.assertIn(leaf_name, switch_docs)
            spec = switch_docs[leaf_name]['spec']
            self.assertEqual(spec.get('groups'), ['mclag-1'])
            self.assertEqual(spec.get('redundancy', {}).get('group'), 'mclag-1')
            self.assertEqual(spec.get('redundancy', {}).get('type'), 'mclag')

        domain_crds = [
            doc for doc in documents
            if doc and doc.get('kind') == 'Connection' and 'mclagDomain' in doc.get('spec', {})
        ]
        self.assertEqual(len(domain_crds), 1)
        domain_spec = domain_crds[0]['spec']['mclagDomain']
        self.assertEqual(len(domain_spec.get('peerLinks', [])), 2)
        self.assertEqual(len(domain_spec.get('sessionLinks', [])), 2)

    def _check_repeated_redundant_groups(self, kind, count):
        plan = TopologyPlan.objects.create(name=f'Two {kind} groups', created_by=self.user)
        PlanSwitchClass.objects.create(
            plan=plan, switch_class_id='leaf', fabric=FabricTypeChoices.FRONTEND,
            hedgehog_role=HedgehogRoleChoices.SERVER_LEAF, device_type_extension=self.device_ext,
            calculated_quantity=count, redundancy_type=kind, redundancy_group='pair', groups=['pair'],
        )
        server = self._create_server_device(plan, 'compute-' + 'x' * 42)
        leaves = [self._create_switch_device(plan, f'leaf-{n}', 'leaf') for n in range(count)]
        expected = []
        for group in range(2):
            pairs = []
            for n, leaf in enumerate(leaves):
                host_port = self._create_interface(server, f'nic{group}-p{n}')
                leaf_port = self._create_interface(leaf, f'E1/{group + 1}')
                cable = self._create_cable(plan, host_port, leaf_port, PortZoneTypeChoices.SERVER)
                cable.custom_field_data.update(hedgehog_connection_id=f'group-{group}',
                                               hedgehog_conn_type=kind)
                cable.save()
                pairs.append((f'{server.name}/{host_port.name}', f'{leaf.name}/{leaf_port.name}'))
            expected.append(sorted(pairs))
        self._create_generation_state(plan, count + 1, 4 * count, 2 * count)
        url = reverse('plugins:netbox_hedgehog:topologyplan_export', args=[plan.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.content)
        docs = [d for d in yaml.safe_load_all(response.content) if d and d['kind'] == 'Connection']
        actual = []
        for doc in docs:
            self.assertEqual(set(doc['spec']), {kind})
            actual.append(sorted((link['server']['port'], link['switch']['port'])
                                 for link in doc['spec'][kind]['links']))
            self.assertLessEqual(len(doc['metadata']['name']), 62)
            self.assertRegex(doc['metadata']['name'], r'^[a-z0-9][a-z0-9-]*[a-z0-9]$')
        self.assertCountEqual(actual, expected)
        self.assertEqual(len({doc['metadata']['name'] for doc in docs}), 2)

    def test_two_mclag_groups_on_one_pair(self):
        self._check_repeated_redundant_groups('mclag', 2)

    def test_two_eslag_groups_on_three_leaves(self):
        self._check_repeated_redundant_groups('eslag', 3)

    def test_export_generates_mclag_connections(self):
        """Server dual-homing to MCLAG pair exports mclag Connection CRD."""
        plan = TopologyPlan.objects.create(
            name='MCLAG Server Export Plan',
            created_by=self.user
        )

        switch_class = PlanSwitchClass.objects.create(
            plan=plan,
            switch_class_id='leaf',
            fabric=FabricTypeChoices.FRONTEND,
            hedgehog_role=HedgehogRoleChoices.SERVER_LEAF,
            device_type_extension=self.device_ext,
            calculated_quantity=2,
            groups=['mclag-1'],
            redundancy_type='mclag',
            redundancy_group='mclag-1',
        )

        PlanMCLAGDomain.objects.create(
            plan=plan,
            domain_id='mclag-1',
            switch_class=switch_class,
            peer_link_count=2,
            session_link_count=2,
            peer_start_port=1,
            session_start_port=1,
            switch_group_name='mclag-1',
            redundancy_type='mclag',
        )

        leaf_01 = self._create_switch_device(plan, 'leaf-01', 'leaf')
        leaf_02 = self._create_switch_device(plan, 'leaf-02', 'leaf')
        server = self._create_server_device(plan, 'compute-01')

        server_iface_1 = self._create_interface(server, 'enp2s1')
        server_iface_2 = self._create_interface(server, 'enp2s2')
        leaf_iface_1 = self._create_interface(leaf_01, 'E1/5')
        leaf_iface_2 = self._create_interface(leaf_02, 'E1/5')

        self._create_cable(plan, server_iface_1, leaf_iface_1, zone=PortZoneTypeChoices.SERVER)
        self._create_cable(plan, server_iface_2, leaf_iface_2, zone=PortZoneTypeChoices.SERVER)

        self._create_generation_state(plan, device_count=3, interface_count=4, cable_count=2)

        url = reverse('plugins:netbox_hedgehog:topologyplan_export', args=[plan.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

        documents = list(yaml.safe_load_all(response.content.decode('utf-8')))
        mclag_crds = [
            doc for doc in documents
            if doc and doc.get('kind') == 'Connection' and 'mclag' in doc.get('spec', {})
        ]
        self.assertEqual(len(mclag_crds), 1)
        links = mclag_crds[0]['spec']['mclag']['links']
        self.assertEqual(len(links), 2)

    def test_export_generates_eslag_connections(self):
        """Server connected to 3-switch ESLAG group exports eslag Connection CRD."""
        plan = TopologyPlan.objects.create(
            name='ESLAG Export Plan',
            created_by=self.user
        )

        switch_class = PlanSwitchClass.objects.create(
            plan=plan,
            switch_class_id='eslag-leaf',
            fabric=FabricTypeChoices.FRONTEND,
            hedgehog_role=HedgehogRoleChoices.SERVER_LEAF,
            device_type_extension=self.device_ext,
            calculated_quantity=3,
            groups=['eslag-1'],
            redundancy_type='eslag',
            redundancy_group='eslag-1',
        )

        PlanMCLAGDomain.objects.create(
            plan=plan,
            domain_id='eslag-1',
            switch_class=switch_class,
            peer_link_count=1,
            session_link_count=1,
            peer_start_port=1,
            session_start_port=1,
            switch_group_name='eslag-1',
            redundancy_type='eslag',
        )

        leaf_01 = self._create_switch_device(plan, 'leaf-01', 'eslag-leaf')
        leaf_02 = self._create_switch_device(plan, 'leaf-02', 'eslag-leaf')
        leaf_03 = self._create_switch_device(plan, 'leaf-03', 'eslag-leaf')
        server = self._create_server_device(plan, 'storage-01')

        server_iface_1 = self._create_interface(server, 'enp2s1')
        server_iface_2 = self._create_interface(server, 'enp2s2')
        server_iface_3 = self._create_interface(server, 'enp2s3')

        self._create_cable(plan, server_iface_1, self._create_interface(leaf_01, 'E1/1'),
                           zone=PortZoneTypeChoices.SERVER)
        self._create_cable(plan, server_iface_2, self._create_interface(leaf_02, 'E1/1'),
                           zone=PortZoneTypeChoices.SERVER)
        self._create_cable(plan, server_iface_3, self._create_interface(leaf_03, 'E1/1'),
                           zone=PortZoneTypeChoices.SERVER)

        self._create_generation_state(plan, device_count=4, interface_count=6, cable_count=3)

        url = reverse('plugins:netbox_hedgehog:topologyplan_export', args=[plan.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

        documents = list(yaml.safe_load_all(response.content.decode('utf-8')))
        eslag_crds = [
            doc for doc in documents
            if doc and doc.get('kind') == 'Connection' and 'eslag' in doc.get('spec', {})
        ]
        self.assertEqual(len(eslag_crds), 1)
        links = eslag_crds[0]['spec']['eslag']['links']
        self.assertEqual(len(links), 3)

    def test_export_generates_bundled_connections(self):
        """Multiple links to a single switch export bundled Connection CRD."""
        plan = TopologyPlan.objects.create(
            name='Bundled Export Plan',
            created_by=self.user
        )

        PlanSwitchClass.objects.create(
            plan=plan,
            switch_class_id='leaf',
            fabric=FabricTypeChoices.FRONTEND,
            hedgehog_role=HedgehogRoleChoices.SERVER_LEAF,
            device_type_extension=self.device_ext,
            calculated_quantity=1,
        )

        leaf = self._create_switch_device(plan, 'leaf-01', 'leaf')
        server = self._create_server_device(plan, 'app-01')

        server_iface_1 = self._create_interface(server, 'enp2s1')
        server_iface_2 = self._create_interface(server, 'enp2s2')
        leaf_iface_1 = self._create_interface(leaf, 'E1/1')
        leaf_iface_2 = self._create_interface(leaf, 'E1/2')

        self._create_cable(plan, server_iface_1, leaf_iface_1, zone=PortZoneTypeChoices.SERVER)
        self._create_cable(plan, server_iface_2, leaf_iface_2, zone=PortZoneTypeChoices.SERVER)

        self._create_generation_state(plan, device_count=2, interface_count=4, cable_count=2)

        url = reverse('plugins:netbox_hedgehog:topologyplan_export', args=[plan.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

        documents = list(yaml.safe_load_all(response.content.decode('utf-8')))
        bundled_crds = [
            doc for doc in documents
            if doc and doc.get('kind') == 'Connection' and 'bundled' in doc.get('spec', {})
        ]
        self.assertEqual(len(bundled_crds), 1)
        links = bundled_crds[0]['spec']['bundled']['links']
        self.assertEqual(len(links), 2)

    def test_switchgroup_emitted_without_plan_mclag_domain(self):
        """SwitchGroup CRD emitted even when no PlanMCLAGDomain exists (issue #330).

        Ingest-created plans (DS5000 L3MH variants) set redundancy_group on
        PlanSwitchClass but never create PlanMCLAGDomain rows. The prior
        implementation raised ValidationError in this case; the fix emits the
        SwitchGroup CRD using the group name from the Switch spec.groups directly.
        """
        plan = TopologyPlan.objects.create(name='#330 No-Domain SwitchGroup Plan',
                                           created_by=self.user)
        PlanSwitchClass.objects.create(
            plan=plan,
            switch_class_id='fe-leaf-330a',
            fabric=FabricTypeChoices.FRONTEND,
            hedgehog_role=HedgehogRoleChoices.SERVER_LEAF,
            device_type_extension=self.device_ext,
            calculated_quantity=2,
            groups=['fe-mclag'],
            redundancy_type='eslag',
            redundancy_group='fe-mclag',
        )
        leaf_01 = self._create_switch_device(plan, 'sg330-leaf-01', 'fe-leaf-330a')
        leaf_02 = self._create_switch_device(plan, 'sg330-leaf-02', 'fe-leaf-330a')
        # One peer-link cable satisfies the export precondition (cable_count > 0).
        a = self._create_interface(leaf_01, 'E1/1')
        b = self._create_interface(leaf_02, 'E1/1')
        self._create_cable(plan, a, b, zone=PortZoneTypeChoices.PEER)
        self._create_generation_state(plan, device_count=2, interface_count=2, cable_count=1)

        url = reverse('plugins:netbox_hedgehog:topologyplan_export', args=[plan.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200,
                         "Export must succeed even without a PlanMCLAGDomain row")

        documents = list(yaml.safe_load_all(response.content.decode('utf-8')))
        switchgroups = [d for d in documents if d and d.get('kind') == 'SwitchGroup']
        self.assertEqual(len(switchgroups), 1,
                         "Exactly one SwitchGroup CRD must be emitted for 'fe-mclag'")
        self.assertEqual(switchgroups[0]['metadata']['name'], 'fe-mclag')
        self.assertEqual(switchgroups[0]['spec'], {},
                         "SwitchGroup spec must be empty per authoritative Hedgehog schema")

    def test_switchgroup_absent_when_no_groups_referenced(self):
        """No SwitchGroup CRDs when switch class has no redundancy_group set."""
        plan = TopologyPlan.objects.create(name='#330 No-SG Plan', created_by=self.user)
        PlanSwitchClass.objects.create(
            plan=plan,
            switch_class_id='fe-leaf-nosg-330',
            fabric=FabricTypeChoices.FRONTEND,
            hedgehog_role=HedgehogRoleChoices.SERVER_LEAF,
            device_type_extension=self.device_ext,
            calculated_quantity=2,
        )
        leaf_01 = self._create_switch_device(plan, 'nosg330-leaf-01', 'fe-leaf-nosg-330')
        leaf_02 = self._create_switch_device(plan, 'nosg330-leaf-02', 'fe-leaf-nosg-330')
        a = self._create_interface(leaf_01, 'E1/1')
        b = self._create_interface(leaf_02, 'E1/1')
        self._create_cable(plan, a, b, zone=PortZoneTypeChoices.PEER)
        self._create_generation_state(plan, device_count=2, interface_count=2, cable_count=1)

        url = reverse('plugins:netbox_hedgehog:topologyplan_export', args=[plan.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

        documents = list(yaml.safe_load_all(response.content.decode('utf-8')))
        switchgroups = [d for d in documents if d and d.get('kind') == 'SwitchGroup']
        self.assertEqual(switchgroups, [],
                         "No SwitchGroup CRDs should be emitted when no groups are referenced")

    def test_switchgroup_domain_backed_path_regression(self):
        """Domain-backed path (PlanMCLAGDomain exists) still emits SwitchGroup correctly."""
        plan = TopologyPlan.objects.create(name='#330 Domain-Backed Regression Plan',
                                           created_by=self.user)
        switch_class = PlanSwitchClass.objects.create(
            plan=plan,
            switch_class_id='fe-leaf-reg-330',
            fabric=FabricTypeChoices.FRONTEND,
            hedgehog_role=HedgehogRoleChoices.SERVER_LEAF,
            device_type_extension=self.device_ext,
            calculated_quantity=2,
            groups=['reg-group'],
            redundancy_type='mclag',
            redundancy_group='reg-group',
        )
        PlanMCLAGDomain.objects.create(
            plan=plan,
            domain_id='reg-domain',
            switch_class=switch_class,
            peer_link_count=2,
            session_link_count=2,
            peer_start_port=1,
            session_start_port=1,
            switch_group_name='reg-group',
            redundancy_type='mclag',
        )
        leaf_01 = self._create_switch_device(plan, 'reg330-leaf-01', 'fe-leaf-reg-330')
        leaf_02 = self._create_switch_device(plan, 'reg330-leaf-02', 'fe-leaf-reg-330')
        a = self._create_interface(leaf_01, 'E1/1')
        b = self._create_interface(leaf_02, 'E1/1')
        self._create_cable(plan, a, b, zone=PortZoneTypeChoices.PEER)
        self._create_generation_state(plan, device_count=2, interface_count=2, cable_count=1)

        url = reverse('plugins:netbox_hedgehog:topologyplan_export', args=[plan.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

        documents = list(yaml.safe_load_all(response.content.decode('utf-8')))
        switchgroups = [d for d in documents if d and d.get('kind') == 'SwitchGroup']
        self.assertEqual(len(switchgroups), 1,
                         "Domain-backed SwitchGroup must still be emitted correctly")
        self.assertEqual(switchgroups[0]['metadata']['name'], 'reg-group')
        self.assertEqual(switchgroups[0]['spec'], {})


class YAMLExportUITestCase(YAMLExportTestBase):
    """
    Test YAML export UI behavior (DIET-139)

    Validates that:
    - Export button is disabled when generation not completed
    - Export button is enabled when generation completed
    - Button tooltip explains precondition
    """

    def setUp(self):
        """Login before each test"""
        self.client = Client()
        self.client.login(username='testuser', password='testpass123')

    def test_export_button_disabled_without_generation(self):
        """
        Test 12 (Spec): Export YAML button is disabled if generation not completed

        Expected: Button has 'disabled' attribute and tooltip explaining why
        """
        # Create plan without generation
        plan = TopologyPlan.objects.create(
            name='Plan Without Generation',
            created_by=self.user
        )

        # Load plan detail page
        url = reverse('plugins:netbox_hedgehog:topologyplan_detail', args=[plan.pk])
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200,
                        "Plan detail page should load")

        response_text = response.content.decode('utf-8')

        # Button should be present but disabled
        self.assertIn('Export YAML', response_text,
                     "Export YAML button should be present")

        # Check for disabled state (button or link with disabled attribute/class)
        # Note: Exact HTML structure depends on template implementation
        # Looking for common disabled indicators
        has_disabled_indicator = (
            'disabled' in response_text.lower() or
            'btn-secondary' in response_text  # Disabled buttons often use secondary style
        )

        self.assertTrue(has_disabled_indicator,
                       "Export button should indicate disabled state when generation not run")


class YAMLExportProfileAwarePortConfigTestCase(YAMLExportTestBase):
    """
    #737: native 100G ports export per the actual port capability in the bundled
    celestica-ds2000 profile (E1/49 and E1/56 breakout-capable; E1/50-55 speed-only),
    not a global speed threshold. Read-only: calls the exporter helper only.
    """

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        ds2000_type, _ = DeviceType.objects.get_or_create(
            manufacturer=cls.manufacturer, model='DS2000', defaults={'slug': 'ds2000'}
        )
        cls.ds2000_ext, _ = DeviceTypeExtension.objects.update_or_create(
            device_type=ds2000_type,
            defaults={
                'mclag_capable': False,
                'hedgehog_roles': ['server-leaf'],
                'native_speed': 100,
                'supported_breakouts': ['1x100g', '4x25g'],
                'uplink_ports': 0,
                'hedgehog_profile_name': 'celestica-ds2000',
            },
        )
        cls.bo_1x100, _ = BreakoutOption.objects.get_or_create(
            breakout_id='1x100g',
            defaults={'from_speed': 100, 'logical_ports': 1, 'logical_speed': 100},
        )
        cls.bo_4x25, _ = BreakoutOption.objects.get_or_create(
            breakout_id='4x25g',
            defaults={'from_speed': 100, 'logical_ports': 4, 'logical_speed': 25},
        )
        cls.bo_1x25, _ = BreakoutOption.objects.get_or_create(
            breakout_id='1x25g',
            defaults={'from_speed': 25, 'logical_ports': 1, 'logical_speed': 25},
        )

    def _config(self, zones, ext=None):
        plan = TopologyPlan.objects.create(name='Profile Aware Plan', created_by=self.user)
        switch_class = PlanSwitchClass.objects.create(
            plan=plan,
            switch_class_id='ds2000-leaf',
            fabric=FabricTypeChoices.FRONTEND,
            hedgehog_role=HedgehogRoleChoices.SERVER_LEAF,
            device_type_extension=ext or self.ds2000_ext,
            uplink_ports_per_switch=0,
            mclag_pair=False,
            calculated_quantity=1,
            override_quantity=1,
        )
        for index, (port_spec, option) in enumerate(zones):
            SwitchPortZone.objects.create(
                switch_class=switch_class,
                zone_name='zone-%d' % index,
                zone_type=PortZoneTypeChoices.SERVER,
                port_spec=port_spec,
                breakout_option=option,
                allocation_strategy=AllocationStrategyChoices.SEQUENTIAL,
                priority=100 + index,
            )
        from netbox_hedgehog.services.yaml_generator import YAMLGenerator
        return YAMLGenerator(plan=plan)._generate_port_configuration(switch_class)

    def test_speed_only_100g_port_exports_port_speeds(self):
        config = self._config([('50', self.bo_1x100)])
        self.assertEqual(config['portSpeeds'], {'E1/50': '100G'})
        self.assertNotIn('E1/50', config['portBreakouts'])

    def test_breakout_capable_100g_ports_stay_breakouts(self):
        config = self._config([('49', self.bo_1x100), ('56', self.bo_1x100)])
        self.assertEqual(config['portBreakouts'], {'E1/49': '1x100G', 'E1/56': '1x100G'})
        self.assertEqual(config['portSpeeds'], {})

    def test_mixed_zone_splits_by_port_capability(self):
        config = self._config([('49-56', self.bo_1x100)])
        self.assertEqual(set(config['portBreakouts']), {'E1/49', 'E1/56'})
        self.assertEqual(set(config['portSpeeds']), {'E1/%d' % p for p in range(50, 56)})

    def test_supported_multilane_mode_stays_breakout(self):
        config = self._config([('49', self.bo_4x25)])
        self.assertEqual(config['portBreakouts'], {'E1/49': '4x25G'})
        self.assertEqual(config['portSpeeds'], {})

    def test_25g_speed_only_ports_unchanged(self):
        config = self._config([('1-4', self.bo_1x25)])
        self.assertEqual(config['portSpeeds'], {'E1/%d' % p: '25G' for p in range(1, 5)})
        self.assertEqual(config['portBreakouts'], {})

    def test_no_breakout_option_native_speed_uses_port_capability(self):
        config = self._config([('49-50', None)])
        self.assertEqual(config['portBreakouts'], {'E1/49': '1x100G'})
        self.assertEqual(config['portSpeeds'], {'E1/50': '100G'})

    def test_impossible_split_on_speed_only_port_is_rejected(self):
        from django.core.exceptions import ValidationError
        with self.assertRaises(ValidationError) as ctx:
            self._config([('50', self.bo_4x25)])
        self.assertIn('E1/50', str(ctx.exception))

    def test_impossible_speed_on_speed_only_port_is_rejected(self):
        from django.core.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            self._config([('1', self.bo_1x100)])  # SFP28-25G does not support 100G

    def test_unknown_profile_keeps_existing_fallback(self):
        # Base fixture extension uses the non-bundled 'test-switch-profile' name.
        config = self._config([('1-2', self.breakout_4x200), ('3', None)], ext=self.device_ext)
        self.assertEqual(config['portBreakouts']['E1/1'], '4x200G')
        self.assertEqual(config['portBreakouts']['E1/3'], '1x800G')
        self.assertEqual(config['portSpeeds'], {})

    def test_800g_native_profile_export_unchanged(self):
        ds5000_type, _ = DeviceType.objects.get_or_create(
            manufacturer=self.manufacturer, model='DS5000-real', defaults={'slug': 'ds5000-real'}
        )
        ext = DeviceTypeExtension.objects.create(
            device_type=ds5000_type, mclag_capable=False, hedgehog_roles=['server-leaf'],
            native_speed=800, supported_breakouts=['1x800g', '4x200g'], uplink_ports=0,
            hedgehog_profile_name='celestica-ds5000',
        )
        config = self._config([('1', self.breakout_4x200), ('2', self.breakout_1x800)], ext=ext)
        self.assertEqual(config['portBreakouts'], {'E1/1': '4x200G', 'E1/2': '1x800G'})
        self.assertEqual(config['portSpeeds'], {})


class YAMLExportProfileCapabilityEndpointTestCase(YAMLExportTestBase):
    """
    #737 review fixes: inventory-backed DS2000 export through the real endpoint, plus
    capability-resolution controls. Expected values are independent literals.
    """

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.ds2000_type, _ = DeviceType.objects.get_or_create(
            manufacturer=cls.manufacturer, model='DS2000', defaults={'slug': 'ds2000'}
        )
        cls.ds2000_ext, _ = DeviceTypeExtension.objects.update_or_create(
            device_type=cls.ds2000_type,
            defaults={
                'mclag_capable': False, 'hedgehog_roles': ['server-leaf'],
                'native_speed': 100, 'supported_breakouts': ['1x100g', '4x25g'],
                'uplink_ports': 0, 'hedgehog_profile_name': 'celestica-ds2000',
            },
        )
        ds5000_type, _ = DeviceType.objects.get_or_create(
            manufacturer=cls.manufacturer, model='DS5000-real', defaults={'slug': 'ds5000-real'}
        )
        cls.ds5000_ext, _ = DeviceTypeExtension.objects.update_or_create(
            device_type=ds5000_type,
            defaults={
                'mclag_capable': False, 'hedgehog_roles': ['server-leaf'],
                'native_speed': 800, 'supported_breakouts': ['1x800g', '4x200g'],
                'uplink_ports': 0, 'hedgehog_profile_name': 'celestica-ds5000',
            },
        )

        def option(breakout_id, from_speed, ports, speed):
            return BreakoutOption.objects.get_or_create(
                breakout_id=breakout_id,
                defaults={'from_speed': from_speed, 'logical_ports': ports,
                          'logical_speed': speed},
            )[0]

        cls.bo_1x100 = option('1x100g', 100, 1, 100)
        cls.bo_4x25 = option('4x25g', 100, 4, 25)
        cls.bo_4x10 = option('4x10g', 40, 4, 10)
        cls.bo_1x50 = option('1x50g', 50, 1, 50)
        cls.bo_1x25 = option('1x25g', 25, 1, 25)

    def setUp(self):
        self.client = Client()
        self.client.login(username='testuser', password='testpass123')
        from unittest import mock
        from netbox_hedgehog.services import yaml_generator
        patcher = mock.patch.dict(yaml_generator._PORT_CAPABILITY_CACHE, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    # -- helpers ---------------------------------------------------------------------
    def _plan_with_zones(self, zones, class_ext=None):
        plan = TopologyPlan.objects.create(name='Cap Plan', created_by=self.user)
        switch_class = PlanSwitchClass.objects.create(
            plan=plan, switch_class_id='ds2000-leaf', fabric=FabricTypeChoices.FRONTEND,
            hedgehog_role=HedgehogRoleChoices.SERVER_LEAF,
            device_type_extension=class_ext or self.ds2000_ext,
            uplink_ports_per_switch=0, mclag_pair=False,
            calculated_quantity=1, override_quantity=1,
        )
        for index, (port_spec, option) in enumerate(zones):
            SwitchPortZone.objects.create(
                switch_class=switch_class, zone_name='zone-%d' % index,
                zone_type=PortZoneTypeChoices.SERVER, port_spec=port_spec,
                breakout_option=option,
                allocation_strategy=AllocationStrategyChoices.SEQUENTIAL,
                priority=100 + index,
            )
        return plan, switch_class

    def _inventory(self, plan, interface_names):
        switch = Device.objects.create(
            name='ds2000-leaf-01', device_type=self.ds2000_type,
            role=self.leaf_role, site=self.site,
            custom_field_data={
                'hedgehog_plan_id': str(plan.pk), 'hedgehog_class': 'ds2000-leaf',
                'hedgehog_role': 'server-leaf', 'hedgehog_fabric': 'frontend',
                'boot_mac': '0c:20:12:ff:00:01',
            },
        )
        for index, name in enumerate(interface_names):
            server = Device.objects.create(
                name='srv-%02d' % index, device_type=self.server_type,
                role=self.server_role, site=self.site,
                custom_field_data={'hedgehog_plan_id': str(plan.pk)},
            )
            a = Interface.objects.create(device=switch, name=name, type='100gbase-x-qsfp28')
            b = Interface.objects.create(device=server, name='eth0', type='100gbase-x-qsfp28')
            cable = Cable(a_terminations=[a], b_terminations=[b])
            cable.custom_field_data = {
                'hedgehog_plan_id': str(plan.pk), 'hedgehog_zone': PortZoneTypeChoices.SERVER,
            }
            cable.save()
        GenerationState.objects.create(
            plan=plan, status=GenerationStatusChoices.GENERATED,
            device_count=1 + len(interface_names), interface_count=2 * len(interface_names),
            cable_count=len(interface_names), snapshot={'marker': 'preserved'},
        )

    def _binding(self, plan):
        plan.refresh_from_db()
        state = GenerationState.objects.get(plan=plan)
        pid = str(plan.pk)
        return (
            plan.last_updated,
            sorted(Device.objects.filter(
                custom_field_data__hedgehog_plan_id=pid).values_list('pk', 'name')),
            sorted(Interface.objects.filter(
                device__custom_field_data__hedgehog_plan_id=pid).values_list('pk', 'name')),
            sorted(Cable.objects.filter(
                custom_field_data__hedgehog_plan_id=pid).values_list('pk', flat=True)),
            sorted(SwitchPortZone.objects.filter(
                switch_class__plan=plan).values_list('pk', 'port_spec', 'breakout_option_id')),
            (state.status, state.snapshot, state.device_count, state.interface_count,
             state.cable_count),
        )

    def _export(self, plan):
        return self.client.get(
            reverse('plugins:netbox_hedgehog:topologyplan_export', args=[plan.pk]))

    def _docs(self, response):
        return [d for d in yaml.safe_load_all(response.content.decode('utf-8')) if d]

    def _config(self, switch_class, profile_name=None):
        from netbox_hedgehog.services.yaml_generator import YAMLGenerator
        return YAMLGenerator(plan=switch_class.plan)._generate_port_configuration(
            switch_class, profile_name=profile_name)

    # -- finding 5: real endpoint ----------------------------------------------------
    def test_ds2000_export_endpoint_native_vs_breakout_and_lane_endpoints(self):
        plan, _ = self._plan_with_zones([
            ('49', self.bo_4x25), ('50', self.bo_1x100), ('56', self.bo_1x100),
        ])
        self._inventory(plan, ['E1/49/1', 'E1/50', 'E1/56'])
        before = self._binding(plan)

        response = self._export(plan)

        self.assertEqual(response.status_code, 200)
        docs = self._docs(response)
        switch = [d for d in docs if d['kind'] == 'Switch'][0]['spec']
        self.assertEqual(switch['profile'], 'celestica-ds2000')
        self.assertEqual(switch['portSpeeds'], {'E1/50': '100G'})
        self.assertEqual(switch['portBreakouts'], {'E1/49': '4x25G', 'E1/56': '1x100G'})
        endpoints = {
            d['spec']['unbundled']['link']['switch']['port']
            for d in docs if d['kind'] == 'Connection' and 'unbundled' in d['spec']
        }
        self.assertEqual(endpoints, {
            'ds2000-leaf-01/E1/49/1', 'ds2000-leaf-01/E1/50', 'ds2000-leaf-01/E1/56',
        })
        self.assertEqual(self._binding(plan), before)

    def test_ds2000_export_endpoint_rejects_impossible_split_visibly(self):
        plan, _ = self._plan_with_zones([('50', self.bo_4x25)])
        self._inventory(plan, ['E1/50/1'])
        before = self._binding(plan)

        response = self._export(plan)

        self.assertEqual(response.status_code, 400)
        text = response.content.decode('utf-8')
        self.assertIn('YAML generation failed', text)
        self.assertIn('E1/50', text)
        self.assertIn('speed-only', text)
        self.assertEqual(self._binding(plan), before)

    # -- finding 1: resolved breakout beats the numeric threshold --------------------
    def test_ds2000_supported_4x10g_stays_breakout(self):
        _, switch_class = self._plan_with_zones([('49', self.bo_4x10), ('56', self.bo_4x10)])
        config = self._config(switch_class)
        self.assertEqual(config['portBreakouts'], {'E1/49': '4x10G', 'E1/56': '4x10G'})
        self.assertEqual(config['portSpeeds'], {})

    def test_ds5000_supported_1x50g_stays_breakout(self):
        _, switch_class = self._plan_with_zones([('1', self.bo_1x50)], class_ext=self.ds5000_ext)
        config = self._config(switch_class)
        self.assertEqual(config['portBreakouts'], {'E1/1': '1x50G'})
        self.assertEqual(config['portSpeeds'], {})

    def test_unresolved_port_keeps_legacy_threshold(self):
        # E1/98 and E1/99 do not exist in the DS2000 profile: legacy rule applies.
        _, switch_class = self._plan_with_zones([('99', self.bo_1x25), ('98', self.bo_1x100)])
        config = self._config(switch_class)
        self.assertEqual(config['portSpeeds'], {'E1/99': '25G'})
        self.assertEqual(config['portBreakouts'], {'E1/98': '1x100G'})

    def test_10g_25g_800g_compatibility(self):
        _, ds2000 = self._plan_with_zones([('1-2', self.bo_1x25)])
        self.assertEqual(self._config(ds2000)['portSpeeds'], {'E1/1': '25G', 'E1/2': '25G'})
        _, ds5000 = self._plan_with_zones(
            [('1', self.breakout_4x200), ('2', self.breakout_1x800)], class_ext=self.ds5000_ext)
        config = self._config(ds5000)
        self.assertEqual(config['portBreakouts'], {'E1/1': '4x200G', 'E1/2': '1x800G'})

    # -- finding 4: inventory profile is authoritative -------------------------------
    def test_inventory_profile_overrides_mismatched_plan_class_profile(self):
        # Plan class now references DS5000, but the retained inventory device is DS2000.
        plan, switch_class = self._plan_with_zones(
            [('50', self.bo_1x100)], class_ext=self.ds5000_ext)
        self._inventory(plan, ['E1/50'])
        before = self._binding(plan)

        response = self._export(plan)

        self.assertEqual(response.status_code, 200)
        switch = [d for d in self._docs(response) if d['kind'] == 'Switch'][0]['spec']
        self.assertEqual(switch['profile'], 'celestica-ds2000')
        self.assertEqual(switch['portSpeeds'], {'E1/50': '100G'})
        self.assertNotIn('portBreakouts', switch)
        self.assertEqual(self._binding(plan), before)
        # Direct helper compatibility: no profile argument uses the plan class profile.
        self.assertEqual(self._config(switch_class)['portSpeeds'], {})

    # -- finding 2: failures are explicit, uncached, and recoverable -----------------
    def test_parse_failure_is_explicit_not_cached_and_recovers(self):
        from unittest import mock
        from django.core.exceptions import ValidationError
        from netbox_hedgehog.services import yaml_generator
        from netbox_hedgehog.services.yaml_generator import YAMLGenerator
        from netbox_hedgehog.utils.fabric_import import FabricProfileGoParser

        with mock.patch.object(
            FabricProfileGoParser, 'parse_profile_from_file', side_effect=ValueError('boom')
        ):
            with self.assertRaises(ValidationError) as ctx:
                YAMLGenerator._load_port_capabilities('celestica-ds2000')
        self.assertIn('boom', str(ctx.exception))
        self.assertNotIn('celestica-ds2000', yaml_generator._PORT_CAPABILITY_CACHE)

        caps = YAMLGenerator._load_port_capabilities('celestica-ds2000')
        self.assertEqual(caps['E1/50']['kind'], 'speed')
        self.assertEqual(caps['E1/49']['kind'], 'breakout')

    def test_unrelated_unreadable_file_does_not_disable_requested_profile(self):
        from pathlib import Path
        from unittest import mock
        from netbox_hedgehog.services.yaml_generator import YAMLGenerator
        original = Path.read_text

        def flaky(path, *args, **kwargs):
            if path.name != 'p_bcm_celestica_ds2000.go':
                raise OSError('unrelated read failure')
            return original(path, *args, **kwargs)

        with mock.patch.object(Path, 'read_text', autospec=True, side_effect=flaky):
            caps = YAMLGenerator._load_port_capabilities('celestica-ds2000')
        self.assertEqual(caps['E1/50']['kind'], 'speed')

    def test_unreadable_files_without_match_raise_and_are_not_cached(self):
        from pathlib import Path
        from unittest import mock
        from django.core.exceptions import ValidationError
        from netbox_hedgehog.services import yaml_generator
        from netbox_hedgehog.services.yaml_generator import YAMLGenerator

        with mock.patch.object(Path, 'read_text', side_effect=OSError('disk')):
            with self.assertRaises(ValidationError):
                YAMLGenerator._load_port_capabilities('celestica-ds2000')
        self.assertNotIn('celestica-ds2000', yaml_generator._PORT_CAPABILITY_CACHE)

    def test_genuinely_missing_profile_uses_documented_fallback(self):
        from netbox_hedgehog.services.yaml_generator import YAMLGenerator
        self.assertEqual(YAMLGenerator._load_port_capabilities('no-such-profile'), {})


class GroupedSwitchExportTestCase(TestCase):
    """DIET-818: verify imported templates, actual cables and native group speed fields."""

    @classmethod
    def setUpTestData(cls):
        # --keepdb can retain pre-upgrade policy. Exercise the fresh fill path
        # explicitly, then reconstruct the old non-empty policy in the upgrade test.
        DeviceTypeExtension.objects.filter(
            device_type__slug__in=['edgecore-dcs203', 'dell-s5248f-on']
        ).update(supported_breakouts=[])
        call_command('load_diet_reference_data', stdout=StringIO())
        cls.admin = User.objects.create_superuser(username='group-admin', password='test')

    def test_all_grouped_templates_and_repeat_import(self):
        for slug, total in [('dell-s5248f-on', 56), ('edgecore-dcs203', 58)]:
            with self.subTest(slug=slug):
                templates = InterfaceTemplate.objects.filter(device_type__slug=slug)
                self.assertCountEqual(templates.values_list('name', flat=True),
                                      [f'E1/{n}' for n in range(1, total + 1)])
                self.assertEqual(templates.filter(type='25gbase-x-sfp28').count(), 48)
                self.assertEqual(templates.filter(name__in=[f'E1/{n}' for n in range(1, 49)],
                                                  type='25gbase-x-sfp28').count(), 48)
                templates.filter(name='E1/1').update(description='site-specific')
                before = list(templates.order_by('pk').values_list('pk', 'name', 'type', 'description'))
                call_command('load_diet_reference_data', stdout=StringIO())
                self.assertEqual(list(templates.order_by('pk').values_list('pk', 'name', 'type', 'description')),
                                 before)

    def _generate(self, slug):
        self.client.force_login(self.admin)
        plan = TopologyPlan.objects.create(name=slug, created_by=self.admin)
        server = PlanServerClass.objects.create(
            plan=plan, server_class_id='host', category=ServerClassCategoryChoices.INFRASTRUCTURE,
            quantity=2, gpus_per_server=0, server_device_type=DeviceType.objects.get(slug='storage-server-200g'),
        )
        nic = PlanServerNIC.objects.create(
            server_class=server, nic_id='nic-fe', module_type=ModuleType.objects.get(model='AOC-S25G6-M2S-O'),
        )
        leaf = PlanSwitchClass.objects.create(
            plan=plan, switch_class_id='leaf', fabric_name='frontend', uplink_ports_per_switch=0,
            hedgehog_role=HedgehogRoleChoices.SERVER_LEAF,
            device_type_extension=DeviceTypeExtension.objects.get(device_type__slug=slug),
        )
        zone = SwitchPortZone.objects.create(
            switch_class=leaf, zone_name='downlinks', zone_type=PortZoneTypeChoices.SERVER,
            port_spec='1-2', breakout_option=BreakoutOption.objects.get(breakout_id='1x25g'),
        )
        PlanServerConnection.objects.create(
            server_class=server, connection_id='frontend', nic=nic, port_index=0,
            ports_per_connection=1, hedgehog_conn_type=ConnectionTypeChoices.UNBUNDLED,
            distribution=ConnectionDistributionChoices.SAME_SWITCH, target_zone=zone, speed=25,
        )
        recalculate = reverse('plugins:netbox_hedgehog:topologyplan_recalculate', args=[plan.pk])
        self.assertEqual(self.client.post(recalculate, follow=True).status_code, 200)
        leaf.refresh_from_db()
        self.assertEqual(leaf.calculated_quantity, 1, 'expected one switch after 25G zone calculation')
        DeviceGenerator(plan).generate_all()
        return plan, leaf

    def _verify_export(self, slug):
        plan, _ = self._generate(slug)
        endpoints = []
        for cable in Cable.objects.filter(custom_field_data__hedgehog_plan_id=str(plan.pk)):
            a, = cable.a_terminations
            b, = cable.b_terminations
            endpoints.append((f'{a.device.name}/{a.name}', f'{b.device.name}/{b.name}'))
        self.assertCountEqual(endpoints, [
            ('host-001/nic-fe-port0', 'leaf-01/E1/1'), ('host-002/nic-fe-port0', 'leaf-01/E1/2'),
        ])
        response = self.client.get(reverse('plugins:netbox_hedgehog:topologyplan_export', args=[plan.pk]))
        self.assertEqual(response.status_code, 200, response.content)
        docs = [doc for doc in yaml.safe_load_all(response.content) if doc]
        switch, = [doc['spec'] for doc in docs if doc['kind'] == 'Switch']
        self.assertEqual(switch['profile'], slug)
        self.assertEqual(switch.get('portGroupSpeeds'), {'1': '25G'})
        self.assertNotIn('portSpeeds', switch)
        self.assertNotIn('portBreakouts', switch)
        links = [doc['spec']['unbundled']['link'] for doc in docs if doc['kind'] == 'Connection']
        self.assertCountEqual([(link['server']['port'], link['switch']['port']) for link in links], endpoints)

    def test_dell_http_export(self):
        self._verify_export('dell-s5248f-on')

    def test_edgecore_http_export(self):
        self._verify_export('edgecore-dcs203')

    def test_incompatible_zones_cannot_overwrite_group_speed(self):
        from django.core.exceptions import ValidationError
        from netbox_hedgehog.services.yaml_generator import YAMLGenerator

        plan, leaf = self._generate('dell-s5248f-on')
        other = SwitchPortZone.objects.create(
            switch_class=leaf, zone_name='other', zone_type=PortZoneTypeChoices.SERVER,
            port_spec='3', breakout_option=BreakoutOption.objects.get(breakout_id='1x10g'),
        )
        generator = YAMLGenerator(plan=plan)
        with self.assertRaisesRegex(ValidationError, 'group 1'):
            generator._generate_port_configuration(leaf)
        other.port_spec = '5'
        other.save()
        self.assertEqual(generator._generate_port_configuration(leaf)['portGroupSpeeds'],
                         {'1': '25G', '2': '10G'})
        other.breakout_option = BreakoutOption.objects.get(breakout_id='4x25g')
        other.save()
        with self.assertRaisesRegex(ValidationError, 'speed-only'):
            generator._generate_port_configuration(leaf)

    def test_upgrade_restores_grouped_bays_and_only_opted_in_stock_policy(self):
        from pathlib import Path
        from dcim.models import ModuleBayTemplate

        slug = 'edgecore-dcs203'
        ext = DeviceTypeExtension.objects.get(device_type__slug=slug)
        old = ['1x100g', '1x40g', '4x10g', '4x25g']
        self.assertEqual(ext.supported_breakouts, sorted(old + ['1x10g', '1x25g']))
        ext.supported_breakouts = old
        ext.save()
        grouped = [f'E1/{n}' for n in range(1, 49)]
        bays = ModuleBayTemplate.objects.filter(device_type=ext.device_type, name__in=grouped)
        # Model an earlier install inside this rollback-only test transaction.
        bays.delete()
        self.assertFalse(bays.exists())

        def refresh(**options):
            call_command('import_fabric_profiles', profiles=slug, verbosity=2,
                         source_dir=str(Path(__file__).resolve().parents[2] / 'fabric_profiles'),
                         stdout=StringIO(), **options)
            ext.refresh_from_db()

        refresh()
        self.assertEqual(ext.supported_breakouts, old)
        self.assertCountEqual(bays.values_list('name', flat=True), grouped)
        refresh(repair_group_speeds=True)
        self.assertEqual(ext.supported_breakouts, sorted(old + ['1x10g', '1x25g']))
        self._verify_export(slug)

    def test_upgrade_preserves_restricted_policy_and_site_identity(self):
        from pathlib import Path

        slug = 'edgecore-dcs203'
        ext = DeviceTypeExtension.objects.get(device_type__slug=slug)
        for profile, policy in [
            (slug, ['1x100g']),
            ('site-edge', ['1x100g', '1x40g', '4x10g', '4x25g']),
        ]:
            ext.hedgehog_profile_name = profile
            ext.supported_breakouts = policy
            ext.save()
            call_command('import_fabric_profiles', profiles=slug, verbosity=2, repair_group_speeds=True,
                         source_dir=str(Path(__file__).resolve().parents[2] / 'fabric_profiles'),
                         stdout=StringIO())
            ext.refresh_from_db()
            self.assertEqual(ext.hedgehog_profile_name, profile)
            self.assertEqual(ext.supported_breakouts, policy)
