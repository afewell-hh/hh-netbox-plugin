"""
Regression test for UC Case 128 GPU with NIC modeling (DIET-173).

Validates that the setup_case_128gpu_odd_ports management command works
correctly with required nic FK and port_index fields.

Expected behavior:
- Command runs without errors
- All PlanServerConnection objects have nic set
- Frontend connections use BlueField-3 BF3220
- Backend rails use Supermicro AOC-CX766003N-SQ0 (single-port 400G OSFP)
- Device generation succeeds
- YAML export does NOT include Module metadata (DIET-internal, not Hedgehog API contract)
- NetBox inventory (Device/Module) does contain Module metadata
"""

from django.test import TestCase, tag
from django.core.management import call_command
from io import StringIO

from dcim.models import Device, Module, Interface, ModuleType

from netbox_hedgehog.models.topology_planning import (
    TopologyPlan,
    PlanServerClass,
    PlanServerConnection,
)
from netbox_hedgehog.services.device_generator import DeviceGenerator
from netbox_hedgehog.services.yaml_generator import YAMLGenerator


@tag('slow', 'regression')
class UCCase128NICModelingRegressionTestCase(TestCase):
    """Regression test for UC Case 128 GPU (1 test). SLOW: does full device generation."""

    def test_uc_case_128_with_nic_modeling(self):
        """Test that UC Case 128 command works with NIC modeling."""
        # Run management command
        out = StringIO()
        err = StringIO()
        call_command('setup_case_128gpu_odd_ports', '--clean', '--generate', stdout=out, stderr=err)

        # Verify command succeeded by checking plan exists (not output string)
        plan = TopologyPlan.objects.get(name='UX Case 128GPU Odd Ports')

        # Verify all connections have nic
        connections = PlanServerConnection.objects.filter(
            server_class__plan=plan
        )

        self.assertGreater(connections.count(), 0, "No connections found")

        for conn in connections:
            self.assertIsNotNone(
                conn.nic,
                f"Connection {conn.connection_id} missing nic"
            )
            self.assertIsNotNone(
                conn.port_index,
                f"Connection {conn.connection_id} missing port_index"
            )

        # Verify NIC types
        fe_conns = connections.filter(connection_id='fe')
        be_conns = connections.filter(connection_id__startswith='be-rail-')

        self.assertTrue(fe_conns.exists(), 'No frontend NIC definitions')
        self.assertTrue(be_conns.exists(), 'No backend rail NIC definitions')

        # Frontend should use BlueField-3
        for conn in fe_conns:
            self.assertEqual(conn.nic.module_type.model, 'BlueField-3 BF3220')

        # #799: exact existing SKU; a family-name substring is not capability.
        self.assertEqual(be_conns.count(), 8)
        for conn in be_conns:
            self.assertEqual(
                (conn.nic.module_type.manufacturer.slug, conn.nic.module_type.model),
                ('supermicro', 'AOC-CX766003N-SQ0'),
            )

        # Verify device generation works
        devices = Device.objects.filter(
            tags__slug='hedgehog-generated',
            custom_field_data__hedgehog_plan_id=str(plan.pk)
        )

        self.assertGreater(devices.count(), 0, "No devices generated")

        # NIC-first contract (#297): root slots come from connected plan NICs.
        # Nested connection-media modules are inventory too, but do not own
        # the NIC's interfaces. Check expected NICs positively, not by merely
        # excluding whichever module type caused the old assertion to fail.
        server_devices = devices.filter(role__slug='server')
        self.assertEqual(server_devices.count(), 155)
        server_classes = list(PlanServerClass.objects.filter(plan=plan))
        self.assertTrue(server_classes)
        checked_server_ids = set()
        observed_media_types = set()
        for server_class in server_classes:
            used_nic_ids = set(server_class.connections.values_list('nic_id', flat=True))
            self.assertTrue(used_nic_ids, server_class.server_class_id)
            nic_definitions = list(server_class.nics.filter(pk__in=used_nic_ids))
            self.assertEqual({nic.pk for nic in nic_definitions}, used_nic_ids)
            expected_slots = [(nic.nic_id, nic.module_type_id) for nic in nic_definitions]
            class_servers = list(server_devices.filter(
                custom_field_data__hedgehog_class=server_class.server_class_id,
            ))
            self.assertEqual(len(class_servers), server_class.quantity)
            self.assertTrue(class_servers, server_class.server_class_id)
            for server in class_servers:
                with self.subTest(server=server.name):
                    checked_server_ids.add(server.pk)
                    modules = list(Module.objects.filter(device=server).select_related(
                        'module_bay', 'module_type',
                    ))
                    nic_modules = [module for module in modules
                                   if module.module_bay.module_id is None
                                   and module.module_bay.parent_id is None]
                    self.assertCountEqual(
                        [(module.module_bay.name, module.module_type_id)
                         for module in nic_modules], expected_slots,
                    )
                    nic_module_ids = {module.pk for module in nic_modules}
                    for module in nic_modules:
                        self.assertEqual(module.module_bay.device_id, server.pk)
                        self.assertTrue(
                            Interface.objects.filter(device=server, module=module).exists(),
                            f'No NIC interfaces for {server.name}/{module.module_bay.name}',
                        )
                    for module in modules:
                        if module.module_bay.module_id is not None:
                            self.assertIn(module.module_bay.module_id, nic_module_ids)
                            observed_media_types.add(module.module_type.model)
        self.assertEqual(checked_server_ids, set(server_devices.values_list('pk', flat=True)))
        self.assertIn('RJ45-1000BASE-T', observed_media_types,
                      'The canonical run must still exercise nested connection media')

        # Verify YAML export does NOT include module metadata (DIET/Hedgehog API boundary).
        # spec.modules is DIET-internal: NIC metadata lives in NetBox inventory (Device/Module),
        # not in Hedgehog CRD output (DIET-209 / #211 architecture decision).
        yaml_gen = YAMLGenerator(plan)
        yaml_output = yaml_gen.generate()

        self.assertNotIn(
            'modules:',
            yaml_output,
            "spec.modules must not appear in Server CRDs: NIC metadata is DIET-internal "
            "and is not part of the Hedgehog wiring API contract (DIET-209 / #211).",
        )
        self.assertNotIn(
            'BlueField-3 BF3220',
            yaml_output,
            "NIC model names must not appear in YAML output: belongs in inventory, not CRDs.",
        )
        self.assertNotIn(
            'cage_type:',
            yaml_output,
            "Transceiver attributes must not appear in YAML: DIET-internal only.",
        )
