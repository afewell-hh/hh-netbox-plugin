"""
Integration tests for validate_case_128gpu_pipeline management command (DIET-235).

Three test classes:

  PipelineHappyPathTestCase
    - Full pipeline with a real (but minimal) generated plan using --skip-setup.
    - Verifies summary block content: plan_id, paths, sha256, PASS markers.
    - Does NOT run setup_case_128gpu_odd_ports (too slow for unit suite).
    - hhfab gate tests are skipped if hhfab is not available.

  PipelineHHFabUnavailableTestCase
    - Patches hhfab.is_hhfab_available() to return False.
    - Verifies the command reports SKIPPED (not FAIL) and exits cleanly.

  PipelineExportFailureTestCase
    - Patches export_wiring_yaml call_command to raise CommandError.
    - Verifies the failure propagates immediately with an actionable message.

## Invariants
- Unchanged: generator, export, and validation logic.
- Changed: new pipeline orchestration command only.

## Running locally

    cd /home/ubuntu/afewell-hh/netbox-docker

    # Integration tests (fast, use existing plan)
    docker compose exec netbox python manage.py test \\
        netbox_hedgehog.tests.test_topology_planning.test_128gpu_pipeline_command \\
        --keepdb --verbosity=2

    # Full golden path (uses real 128GPU setup - slow, ~5 min)
    docker compose exec netbox python manage.py validate_case_128gpu_pipeline

    # Skip setup if 128GPU plan is already generated
    docker compose exec netbox python manage.py validate_case_128gpu_pipeline --skip-setup

    # Write artifacts to a specific directory
    docker compose exec netbox python manage.py validate_case_128gpu_pipeline \\
        --skip-setup --output-dir /tmp/my-artifacts
"""

import os
import hashlib
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from dcim.models import Device, DeviceRole, DeviceType, InterfaceTemplate, Manufacturer, Site

from netbox_hedgehog.choices import (
    AllocationStrategyChoices,
    FabricClassChoices,
    ConnectionDistributionChoices,
    ConnectionTypeChoices,
    GenerationStatusChoices,
    HedgehogRoleChoices,
    PortZoneTypeChoices,
    ServerClassCategoryChoices,
)
from netbox_hedgehog.models.topology_planning import (
    BreakoutOption,
    DeviceTypeExtension,
    PlanServerClass,
    PlanServerConnection,
    PlanServerNIC,
    PlanSwitchClass,
    SwitchPortZone,
    TopologyPlan,
)
from netbox_hedgehog.services import hhfab
from netbox_hedgehog.services.device_generator import DeviceGenerator


PLAN_NAME = "UX Case 128GPU Odd Ports"
CI_FABRIC_PATH = Path(__file__).resolve().parents[1] / 'fixtures/hhfab/ci-fabric.yaml'


# ---------------------------------------------------------------------------
# Shared fixture: reuses the minimal _HHFabGateBase pattern - one fe-leaf,
# one server, fully generated. Named differently to avoid DB conflicts.
# ---------------------------------------------------------------------------
class _PipelineBase(TestCase):
    """
    Minimal generated plan used as the 'existing plan' when --skip-setup is passed.

    We inject the PLAN_NAME so the pipeline command can find it via get(name=PLAN_NAME),
    then restore it after each test class.
    """

    @classmethod
    def setUpTestData(cls):
        # We need the plan to be findable by the pipeline command's PLAN_NAME lookup.
        # Create a plan with that exact name for the test run.
        TopologyPlan.objects.filter(name=PLAN_NAME).delete()

        manufacturer, _ = Manufacturer.objects.get_or_create(
            name='Celestica-Pipeline',
            defaults={'slug': 'celestica-pipeline'}
        )
        nvidia, _ = Manufacturer.objects.get_or_create(
            name='NVIDIA-Pipeline',
            defaults={'slug': 'nvidia-pipeline'}
        )

        server_type, _ = DeviceType.objects.get_or_create(
            manufacturer=manufacturer,
            model='GPU-Server-Pipeline',
            defaults={'slug': 'gpu-server-pipeline'}
        )
        for tpl_name in ('p0', 'p1'):
            InterfaceTemplate.objects.get_or_create(
                device_type=server_type,
                name=tpl_name,
                defaults={'type': '200gbase-x-qsfp56'}
            )

        switch_type, _ = DeviceType.objects.get_or_create(
            manufacturer=manufacturer,
            model='DS5000-Pipeline',
            defaults={'slug': 'ds5000-pipeline'}
        )
        device_ext, _ = DeviceTypeExtension.objects.update_or_create(
            device_type=switch_type,
            defaults={
                'mclag_capable': False,
                'hedgehog_roles': ['server-leaf'],
                'native_speed': 800,
                'supported_breakouts': ['1x800g', '2x400g', '4x200g'],
                'uplink_ports': 0,
                'hedgehog_profile_name': 'celestica-ds5000',
            }
        )

        # Use canonical breakout IDs so hhfab accepts the emitted breakout names.
        breakout_4x200, _ = BreakoutOption.objects.get_or_create(
            breakout_id='4x200g',
            defaults={'from_speed': 800, 'logical_ports': 4, 'logical_speed': 200}
        )
        breakout_1x800, _ = BreakoutOption.objects.get_or_create(
            breakout_id='1x800g',
            defaults={'from_speed': 800, 'logical_ports': 1, 'logical_speed': 800}
        )

        server_role, _ = DeviceRole.objects.get_or_create(
            name='Server-Pipeline', defaults={'slug': 'server', 'color': 'aa1409'}
        )
        site, _ = Site.objects.get_or_create(
            name='Pipeline-Site', defaults={'slug': 'pipeline-site'}
        )

        from dcim.models import ModuleType
        nic_module_type, created = ModuleType.objects.get_or_create(
            manufacturer=nvidia,
            model='BlueField-3-Pipeline',
        )
        if created:
            for n in ('m0', 'm1'):
                InterfaceTemplate.objects.create(
                    module_type=nic_module_type, name=n, type='other'
                )

        cls.plan = TopologyPlan.objects.create(
            name=PLAN_NAME,
            customer_name='Pipeline Test',
        )

        server_class = PlanServerClass.objects.create(
            plan=cls.plan,
            server_class_id='pl-fe-gpu',
            server_device_type=server_type,
            category=ServerClassCategoryChoices.GPU,
            quantity=1,
            gpus_per_server=8,
        )
        switch_class = PlanSwitchClass.objects.create(
            plan=cls.plan,
            switch_class_id='pl-fe-leaf',
            fabric_name='frontend',
            fabric_class=FabricClassChoices.MANAGED,
            hedgehog_role=HedgehogRoleChoices.SERVER_LEAF,
            device_type_extension=device_ext,
            uplink_ports_per_switch=0,
            mclag_pair=False,
            calculated_quantity=1,
            override_quantity=1,
        )
        server_zone = SwitchPortZone.objects.create(
            switch_class=switch_class,
            zone_name='server',
            zone_type=PortZoneTypeChoices.SERVER,
            port_spec='1-48',
            breakout_option=breakout_4x200,
            allocation_strategy=AllocationStrategyChoices.SEQUENTIAL,
            priority=100,
        )
        SwitchPortZone.objects.create(
            switch_class=switch_class,
            zone_name='uplink',
            zone_type=PortZoneTypeChoices.UPLINK,
            port_spec='49-50',
            breakout_option=breakout_1x800,
            allocation_strategy=AllocationStrategyChoices.SEQUENTIAL,
            priority=200,
        )
        nic, _ = PlanServerNIC.objects.get_or_create(
            server_class=server_class,
            nic_id='nic-test',
            defaults={'module_type': nic_module_type},
        )
        PlanServerConnection.objects.create(
            server_class=server_class,
            connection_id='frontend',
            nic=nic,
            port_index=0,
            ports_per_connection=2,
            hedgehog_conn_type=ConnectionTypeChoices.UNBUNDLED,
            distribution=ConnectionDistributionChoices.SAME_SWITCH,
            target_zone=server_zone,
            speed=200,
        )

        generator = DeviceGenerator(plan=cls.plan, site=site)
        generator.generate_all()

    @classmethod
    def managed_fabric_names(cls):
        return list(
            cls.plan.switch_classes.filter(
                fabric_class=FabricClassChoices.MANAGED,
            ).exclude(
                fabric_name='',
            ).order_by(
                'fabric_name',
            ).values_list(
                'fabric_name',
                flat=True,
            ).distinct()
        )


# ---------------------------------------------------------------------------
# Test class 1: Happy path (real exports, real hhfab if available)
# ---------------------------------------------------------------------------
class PipelineHappyPathTestCase(_PipelineBase):
    """
    Happy path tests for validate_case_128gpu_pipeline --skip-setup.

    Uses the minimal generated plan from _PipelineBase as the 'existing plan'.
    hhfab validation tests are skipped if hhfab is not available.
    """

    def _run_pipeline(self, extra_args=None):
        """Helper: run pipeline with --skip-setup in a temp dir, return (stdout, tmpdir)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            out = StringIO()
            args = ['validate_case_128gpu_pipeline', '--fabric-config', str(CI_FABRIC_PATH), '--skip-setup', '--output-dir', tmpdir]
            if extra_args:
                args.extend(extra_args)
            call_command(*args, stdout=out)
            return out.getvalue(), tmpdir

    def test_pipeline_exits_cleanly(self):
        """Pipeline command completes without raising CommandError."""
        with tempfile.TemporaryDirectory() as tmpdir:
            out = StringIO()
            call_command(
                'validate_case_128gpu_pipeline', '--fabric-config', str(CI_FABRIC_PATH),
                '--skip-setup',
                '--output-dir', tmpdir,
                stdout=out,
            )

    def test_pipeline_writes_full_artifact(self):
        """Pipeline writes 128gpu-full.yaml to output dir."""
        with tempfile.TemporaryDirectory() as tmpdir:
            call_command(
                'validate_case_128gpu_pipeline', '--fabric-config', str(CI_FABRIC_PATH),
                '--skip-setup', '--output-dir', tmpdir,
                stdout=StringIO(),
            )
            full_path = os.path.join(tmpdir, '128gpu-full.yaml')
            self.assertTrue(os.path.exists(full_path), "128gpu-full.yaml must be written")
            self.assertGreater(os.path.getsize(full_path), 0)

    def test_pipeline_writes_split_artifacts(self):
        """Pipeline writes one split artifact per discovered managed fabric."""
        with tempfile.TemporaryDirectory() as tmpdir:
            call_command(
                'validate_case_128gpu_pipeline', '--fabric-config', str(CI_FABRIC_PATH),
                '--skip-setup', '--output-dir', tmpdir,
                stdout=StringIO(),
            )
            fabrics = self.managed_fabric_names()
            self.assertGreaterEqual(len(fabrics), 1)
            for fabric in fabrics:
                path = os.path.join(tmpdir, f'128gpu-{fabric}.yaml')
                self.assertTrue(
                    os.path.exists(path),
                    f"128gpu-{fabric}.yaml must be written by --split-by-fabric"
                )

    def test_pipeline_summary_includes_plan_id(self):
        """Summary block includes the plan_id."""
        with tempfile.TemporaryDirectory() as tmpdir:
            out = StringIO()
            call_command(
                'validate_case_128gpu_pipeline', '--fabric-config', str(CI_FABRIC_PATH),
                '--skip-setup', '--output-dir', tmpdir,
                stdout=out,
            )
        output = out.getvalue()
        self.assertIn(str(self.plan.pk), output, "Summary must include plan_id")

    def test_pipeline_summary_includes_sha256(self):
        """Summary block includes sha256 for the full artifact and each split artifact."""
        with tempfile.TemporaryDirectory() as tmpdir:
            out = StringIO()
            call_command(
                'validate_case_128gpu_pipeline', '--fabric-config', str(CI_FABRIC_PATH),
                '--skip-setup', '--output-dir', tmpdir,
                stdout=out,
            )
        output = out.getvalue()
        sha256_lines = [ln for ln in output.splitlines() if 'sha256' in ln]
        self.assertGreaterEqual(
            len(sha256_lines), 1 + len(self.managed_fabric_names()),
            "Summary must include sha256 for the full artifact and all split artifacts"
        )

    def test_pipeline_summary_includes_artifact_labels(self):
        """Summary block includes [full] and one label per discovered managed fabric."""
        with tempfile.TemporaryDirectory() as tmpdir:
            out = StringIO()
            call_command(
                'validate_case_128gpu_pipeline', '--fabric-config', str(CI_FABRIC_PATH),
                '--skip-setup', '--output-dir', tmpdir,
                stdout=out,
            )
        output = out.getvalue()
        for label in ['[full]'] + [f'[{fabric}]' for fabric in self.managed_fabric_names()]:
            self.assertIn(label, output, f"Summary must include {label} label")

    @unittest.skipUnless(hhfab.is_hhfab_available(), "hhfab not installed")
    def test_pipeline_hhfab_pass_in_summary(self):
        """When hhfab is available, summary shows PASS for each artifact."""
        with tempfile.TemporaryDirectory() as tmpdir:
            out = StringIO()
            call_command(
                'validate_case_128gpu_pipeline', '--fabric-config', str(CI_FABRIC_PATH),
                '--skip-setup', '--output-dir', tmpdir,
                stdout=out,
            )
        output = out.getvalue()
        pass_lines = [ln for ln in output.splitlines() if 'hhfab  : PASS' in ln]
        self.assertEqual(
            len(pass_lines), 1 + len(self.managed_fabric_names()),
            "Every full/split artifact must show 'hhfab  : PASS' in summary"
        )

    @unittest.skipUnless(hhfab.is_hhfab_available(), "hhfab not installed")
    def test_pipeline_overall_pass_message(self):
        """When all validations pass, final PASS message is printed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            out = StringIO()
            call_command(
                'validate_case_128gpu_pipeline', '--fabric-config', str(CI_FABRIC_PATH),
                '--skip-setup', '--output-dir', tmpdir,
                stdout=out,
            )
        self.assertIn('[PASS] Pipeline complete', out.getvalue())
        self.assertIn(hashlib.sha256(CI_FABRIC_PATH.read_bytes()).hexdigest(), out.getvalue())

    def test_pipeline_plan_not_found_raises_error(self):
        """--skip-setup with no existing plan raises CommandError."""
        with patch(
            'netbox_hedgehog.management.commands.validate_case_128gpu_pipeline.TopologyPlan.objects.get',
            side_effect=TopologyPlan.DoesNotExist,
        ):
            with tempfile.TemporaryDirectory() as tmpdir:
                with self.assertRaises(CommandError) as ctx:
                    call_command(
                        'validate_case_128gpu_pipeline', '--fabric-config', str(CI_FABRIC_PATH),
                        '--skip-setup', '--output-dir', tmpdir,
                        stdout=StringIO(),
                    )
        self.assertIn("not found", str(ctx.exception).lower())


# ---------------------------------------------------------------------------
# Test class 2: hhfab unavailable path
# ---------------------------------------------------------------------------
    @unittest.skipUnless(hhfab.is_hhfab_available(), "hhfab not installed")
    def test_pipeline_without_fabric_input_passes_on_built_in_default(self):
        """Since issue #777, every export embeds a built-in default Fabric CRD
        wide enough for the 128-GPU case (175 devices), so the pipeline no
        longer needs --fabric-config to pass native validation -- that flag
        now exists to override the default's ASN range, not to supply a
        Fabric the exported wiring otherwise lacks."""
        with tempfile.TemporaryDirectory() as directory:
            out = StringIO()
            call_command('validate_case_128gpu_pipeline', '--skip-setup',
                         '--output-dir', directory, stdout=out)
        self.assertIn('[PASS] Pipeline complete', out.getvalue())


class PipelineHHFabUnavailableTestCase(_PipelineBase):
    """
    Tests for when hhfab is not installed.

    Patches hhfab.is_hhfab_available() to return False so the command
    takes the 'skip validation' branch regardless of the local environment.
    """

    def test_hhfab_unavailable_command_completes(self):
        """Pipeline completes without CommandError when hhfab is unavailable."""
        with patch(
            'netbox_hedgehog.management.commands.validate_case_128gpu_pipeline.hhfab.is_hhfab_available',
            return_value=False,
        ):
            with tempfile.TemporaryDirectory() as tmpdir:
                out = StringIO()
                # Should not raise
                call_command(
                    'validate_case_128gpu_pipeline',
                    '--skip-setup', '--output-dir', tmpdir,
                    stdout=out,
                )

    def test_hhfab_unavailable_shows_skip_message(self):
        """When hhfab is unavailable, output mentions hhfab not found."""
        with patch(
            'netbox_hedgehog.management.commands.validate_case_128gpu_pipeline.hhfab.is_hhfab_available',
            return_value=False,
        ):
            with tempfile.TemporaryDirectory() as tmpdir:
                out = StringIO()
                call_command(
                    'validate_case_128gpu_pipeline',
                    '--skip-setup', '--output-dir', tmpdir,
                    stdout=out,
                )
        output = out.getvalue()
        self.assertIn('hhfab', output.lower())
        self.assertIn('skip', output.lower())
        self.assertNotIn('[PASS] Pipeline complete', output)

    def test_hhfab_unavailable_summary_shows_skipped(self):
        """Summary shows SKIPPED (not FAIL) for each artifact when hhfab is unavailable."""
        with patch(
            'netbox_hedgehog.management.commands.validate_case_128gpu_pipeline.hhfab.is_hhfab_available',
            return_value=False,
        ):
            with tempfile.TemporaryDirectory() as tmpdir:
                out = StringIO()
                call_command(
                    'validate_case_128gpu_pipeline',
                    '--skip-setup', '--output-dir', tmpdir,
                    stdout=out,
                )
        output = out.getvalue()
        skipped_lines = [ln for ln in output.splitlines() if 'SKIPPED' in ln]
        self.assertGreaterEqual(
            len(skipped_lines), 1 + len(self.managed_fabric_names()),
            "Summary must show SKIPPED for the full artifact and all split artifacts"
        )

    def test_hhfab_unavailable_artifacts_still_written(self):
        """Even when hhfab is unavailable, export artifacts are still written."""
        with patch(
            'netbox_hedgehog.management.commands.validate_case_128gpu_pipeline.hhfab.is_hhfab_available',
            return_value=False,
        ):
            with tempfile.TemporaryDirectory() as tmpdir:
                call_command(
                    'validate_case_128gpu_pipeline',
                    '--skip-setup', '--output-dir', tmpdir,
                    stdout=StringIO(),
                )
                self.assertTrue(os.path.exists(os.path.join(tmpdir, '128gpu-full.yaml')))


# ---------------------------------------------------------------------------
# Test class 3: Export failure propagation
# ---------------------------------------------------------------------------
class PipelineExportFailureTestCase(_PipelineBase):
    """
    Tests that export failures propagate immediately with actionable errors.

    Patches call_command to raise CommandError on the export step, verifying
    the pipeline command wraps and re-raises with context.
    """

    def test_full_export_failure_raises_command_error(self):
        """CommandError from export_wiring_yaml (full) propagates as 'Full export failed'."""
        original_call = __import__('django.core.management', fromlist=['call_command']).call_command

        def _patched_call(cmd, *args, **kwargs):
            if cmd == 'export_wiring_yaml' and not kwargs.get('split_by_fabric'):
                raise CommandError("Simulated export disk failure")
            return original_call(cmd, *args, **kwargs)

        with patch(
            'netbox_hedgehog.management.commands.validate_case_128gpu_pipeline.call_command',
            side_effect=_patched_call,
        ):
            with tempfile.TemporaryDirectory() as tmpdir:
                with self.assertRaises(CommandError) as ctx:
                    call_command(
                        'validate_case_128gpu_pipeline',
                        '--skip-setup', '--output-dir', tmpdir,
                        stdout=StringIO(),
                    )
        self.assertIn('Full export failed', str(ctx.exception))

    def test_split_export_failure_raises_command_error(self):
        """CommandError from export_wiring_yaml (split) propagates as 'Split export failed'."""
        original_call = __import__('django.core.management', fromlist=['call_command']).call_command

        def _patched_call(cmd, *args, **kwargs):
            if cmd == 'export_wiring_yaml' and kwargs.get('split_by_fabric'):
                raise CommandError("Simulated split export failure")
            return original_call(cmd, *args, **kwargs)

        with patch(
            'netbox_hedgehog.management.commands.validate_case_128gpu_pipeline.call_command',
            side_effect=_patched_call,
        ):
            with tempfile.TemporaryDirectory() as tmpdir:
                with self.assertRaises(CommandError) as ctx:
                    call_command(
                        'validate_case_128gpu_pipeline',
                        '--skip-setup', '--output-dir', tmpdir,
                        stdout=StringIO(),
                    )
        self.assertIn('Split export failed', str(ctx.exception))

    def test_hhfab_validation_failure_raises_command_error(self):
        """hhfab returning success=False raises CommandError naming the failed artifact."""
        with patch(
            'netbox_hedgehog.management.commands.validate_case_128gpu_pipeline.hhfab.is_hhfab_available',
            return_value=True,
        ), patch(
            'netbox_hedgehog.management.commands.validate_case_128gpu_pipeline.hhfab.validate_yaml',
            return_value=(False, '', 'simulated hhfab error'),
        ):
            with tempfile.TemporaryDirectory() as tmpdir:
                with self.assertRaises(CommandError) as ctx:
                    call_command(
                        'validate_case_128gpu_pipeline',
                        '--skip-setup', '--output-dir', tmpdir,
                        stdout=StringIO(),
                    )
        self.assertIn('Pipeline FAILED', str(ctx.exception))
        self.assertIn('full', str(ctx.exception))  # first failed artifact named


class PipelineFabricInputTestCase(TestCase):
    """Invalid caller input must not reach destructive setup or output creation."""

    def test_invalid_fabric_input_stops_before_setup_or_output(self):
        sentinel = 'must-not-echo-pipeline-context-142'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            file = root / 'context.yaml'
            cases = [None, b'\xff', ('secret: [' + sentinel).encode(),
                     ('kind: Fabricator\nsecret: ' + sentinel).encode(), b'---\nnull\n']
            for index, content in enumerate(cases):
                if content is not None:
                    file.write_bytes(content)
                supplied = root / 'absent.yaml' if content is None else file
                output = root / ('output-' + str(index))
                out = StringIO()
                with self.subTest(case=index), patch(
                    'netbox_hedgehog.management.commands.validate_case_128gpu_pipeline.call_command',
                ) as setup:
                    with self.assertRaises(CommandError) as error:
                        call_command('validate_case_128gpu_pipeline',
                                     '--fabric-config', str(supplied),
                                     '--output-dir', str(output), stdout=out)
                    setup.assert_not_called()
                    self.assertFalse(output.exists())
                    self.assertIn('Fabric configuration', str(error.exception))
                    self.assertNotIn(sentinel, str(error.exception) + out.getvalue())

    def test_directory_as_fabric_input_stops_before_setup(self):
        with tempfile.TemporaryDirectory() as directory, patch(
            'netbox_hedgehog.management.commands.validate_case_128gpu_pipeline.call_command',
        ) as setup:
            output = Path(directory) / 'not-created'
            with self.assertRaisesMessage(CommandError, 'readable UTF-8 file'):
                call_command('validate_case_128gpu_pipeline',
                             '--fabric-config', directory, '--output-dir', str(output))
            setup.assert_not_called()
            self.assertFalse(output.exists())


class PipelineExplicitContextHandoffTestCase(_PipelineBase):
    def test_every_native_artifact_receives_original_context(self):
        """Every exported artifact (full + each split fabric) embeds the same
        supplied Fabric context as its own Fabric CRD (issue #781 Finding C:
        one mechanism decides Fabric content, not a separate per-validation-call
        sidecar), so hhfab validates each artifact standalone with no second
        file required."""
        import yaml
        context = CI_FABRIC_PATH.read_bytes().replace(b'\n', b'\r\n')
        expected_fabric = yaml.safe_load(context)
        with tempfile.TemporaryDirectory() as directory:
            context_path = Path(directory) / 'context.yaml'
            context_path.write_bytes(context)
            out = StringIO()
            with patch.object(hhfab, 'is_hhfab_available', return_value=True), patch.object(
                hhfab, 'validate_yaml', return_value=(True, '', ''),
            ) as validate:
                call_command('validate_case_128gpu_pipeline', '--skip-setup',
                             '--fabric-config', str(context_path),
                             '--output-dir', str(Path(directory) / 'artifacts'), stdout=out)
            self.assertEqual(validate.call_count, 1 + len(self.managed_fabric_names()))
            self.assertNotIn('fabric_yaml', (validate.call_args_list[0].kwargs or {}),
                              "content already embeds the Fabric CRD; no sidecar should be passed")
            for call in validate.call_args_list:
                content = call.args[0]
                fabric_docs = [
                    doc for doc in yaml.safe_load_all(content)
                    if doc and doc.get('kind') == 'Fabric'
                ]
                self.assertEqual(fabric_docs, [expected_fabric])
            self.assertIn(hashlib.sha256(context).hexdigest(), out.getvalue())


class NativeExportNameUnitTestCase(unittest.TestCase):
    """Name-format invariants; no ORM, native execution or topology claim."""

    def setUp(self):
        from netbox_hedgehog.services.yaml_generator import YAMLGenerator
        self.generator = object.__new__(YAMLGenerator)
        self.generator._device_crd_names = {}

    def test_62_boundary_and_stable_short_names(self):
        self.assertEqual(self.generator._sanitize_name('Existing_Name'), 'existing-name')
        self.assertEqual(self.generator._sanitize_name('a' * 62), 'a' * 62)
        name = self.generator._sanitize_name('a' * 63)
        self.assertLessEqual(len(name), 62)
        self.assertRegex(name, r'^[a-z0-9][a-z0-9-]*[a-z0-9]$')
        self.assertEqual(name, self.generator._sanitize_name('a' * 63))

    def test_long_common_prefixes_remain_distinct(self):
        prefix = 'long-device-prefix-' * 8
        left = self.generator._sanitize_name(prefix + 'left')
        right = self.generator._sanitize_name(prefix + 'right')
        self.assertNotEqual(left, right)
        self.assertLessEqual(len(left), 62)
        self.assertLessEqual(len(right), 62)

    def test_composed_unbundled_names_keep_endpoint_references(self):
        def connection(server_name, switch_name, interface):
            return self.generator._create_unbundled_crd({
                'server_device': SimpleNamespace(pk=1, name=server_name),
                'server_iface': SimpleNamespace(name=interface),
                'switch_device': SimpleNamespace(pk=2, name=switch_name),
                'switch_iface': SimpleNamespace(name='E1/1/2'),
            })
        short = connection('server-01', 'leaf-01', 'p0')
        self.assertEqual(short['metadata']['name'], 'server-01-p0--unbundled--leaf-01')
        first = connection('gpu-with-backend-001', 'be-rail-leaf-01', 'be-rail-0-port0')
        second = connection('gpu-with-backend-001', 'be-rail-leaf-02', 'be-rail-0-port0')
        self.assertLessEqual(len(first['metadata']['name']), 62)
        self.assertNotEqual(first['metadata']['name'], second['metadata']['name'])
        self.assertEqual(first['spec']['unbundled']['link'], {
            'server': {'port': 'gpu-with-backend-001/be-rail-0-port0'},
            'switch': {'port': 'be-rail-leaf-01/E1/1/2'},
        })

    def test_device_collision_suffix_stays_within_native_bound(self):
        names = set()
        left = self.generator._generate_unique_crd_name(SimpleNamespace(pk=1, name='a' * 62), names)
        right = self.generator._generate_unique_crd_name(SimpleNamespace(pk=2, name='A' * 62), names)
        self.assertNotEqual(left, right)
        self.assertLessEqual(len(left), 62)
        self.assertLessEqual(len(right), 62)
        self.generator._device_crd_names = {1: left, 2: right}
        self.assertEqual(self.generator._device_crd_name(SimpleNamespace(pk=1, name='ignored')), left)
        self.assertEqual(self.generator._device_crd_name(SimpleNamespace(pk=2, name='ignored')), right)


class NativeExportNameBoundaryTestCase(_PipelineBase):
    @unittest.skipUnless(hhfab.is_hhfab_available(), 'hhfab not installed')
    def test_long_device_names_export_with_resolved_ports_and_native_acceptance(self):
        import yaml
        from netbox_hedgehog.services.yaml_generator import generate_yaml_for_plan
        devices = Device.objects.filter(custom_field_data__hedgehog_plan_id=str(self.plan.pk))
        server = devices.get(role__slug='server')
        switch = devices.get(role__slug='leaf')
        server.name = 'srv-' + 'a' * 59
        switch.name = 'leaf-' + 'b' * 58
        for device in (server, switch):
            device.save(update_fields=['name'])
        original = {server.pk: server.name, switch.pk: switch.name}
        fabric_config = hhfab.validate_fabric_config(CI_FABRIC_PATH.read_bytes().decode('utf-8'))
        content = generate_yaml_for_plan(self.plan, fabric_config=fabric_config)
        documents = [d for d in yaml.safe_load_all(content) if isinstance(d, dict)]
        servers = {d['metadata']['name'] for d in documents if d.get('kind') == 'Server'}
        switches = {d['metadata']['name'] for d in documents if d.get('kind') == 'Switch'}
        connections = [d for d in documents if d.get('kind') == 'Connection']
        self.assertEqual(len(connections), 2)
        for document in documents:
            self.assertLessEqual(len(document['metadata']['name']), 62)
        for connection in connections:
            link = connection['spec']['unbundled']['link']
            self.assertIn(link['server']['port'].split('/', 1)[0], servers)
            self.assertIn(link['switch']['port'].split('/', 1)[0], switches)
        # content already embeds the CI Fabric config above -- never also
        # supply it as a second file to hhfab, or it sees a duplicate
        # Fabric/default resource (issue #781 Finding C).
        success, stdout, stderr = hhfab.validate_yaml(content)
        self.assertTrue(success, stdout + stderr)
        self.assertEqual(dict(Device.objects.filter(pk__in=original).values_list('pk', 'name')), original)
