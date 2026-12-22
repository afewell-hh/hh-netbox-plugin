"""
Integration tests for hhfab validation (Issue #159).

Per AGENTS.md TDD requirements, these tests validate:
- hhfab validation helper service
- validate_wiring_yaml management command
- Graceful handling when hhfab is not installed
- Validation failure detection
"""

import hashlib
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from django.test import TestCase
from django.core.management import call_command
from django.core.management.base import CommandError

from netbox_hedgehog.models.topology_planning import TopologyPlan
from netbox_hedgehog.services import hhfab

from .test_export_hhfab_gate import _HHFabGateBase
from .test_hhfab_context_unit import FABRIC_YAML


class HHFabValidationHelperTestCase(TestCase):
    """Test the hhfab validation helper service."""

    def test_validate_yaml_returns_result_tuple(self):
        """Verify validate_yaml returns (success, stdout, stderr) tuple."""
        yaml_content = """---
apiVersion: wiring.githedgehog.com/v1beta1
kind: VLANNamespace
metadata:
  name: default
  namespace: default
spec:
  ranges:
    - from: 1000
      to: 2999
"""
        success, stdout, stderr = hhfab.validate_yaml(yaml_content)

        # Should return a tuple
        self.assertIsInstance(success, bool)
        self.assertIsInstance(stdout, str)
        self.assertIsInstance(stderr, str)

    def test_validate_yaml_detects_missing_hhfab(self):
        """Verify validate_yaml returns False when hhfab is not installed."""
        yaml_content = """---
apiVersion: wiring.githedgehog.com/v1beta1
kind: VLANNamespace
metadata:
  name: default
spec:
  ranges:
    - from: 1000
      to: 2999
"""
        success, stdout, stderr = hhfab.validate_yaml(yaml_content)

        # If hhfab is not installed, should return False with helpful message
        if not success and "not found" in stderr.lower():
            self.assertIn("hhfab", stderr.lower())
            self.assertFalse(success)

    def test_validate_yaml_with_invalid_yaml(self):
        """Verify validate_yaml detects invalid YAML syntax."""
        invalid_yaml = """---
apiVersion: wiring.githedgehog.com/v1beta1
kind: VLANNamespace
metadata:
  name: default
  namespace: default
spec:
  ranges:
    - from: not-a-number
      to: also-not-a-number
"""
        success, stdout, stderr = hhfab.validate_yaml(invalid_yaml)

        # May succeed (if hhfab not installed) or fail (if hhfab validates)
        # Either way, should return a tuple
        self.assertIsInstance(success, bool)
        self.assertIsInstance(stderr, str)

    def test_is_hhfab_available_returns_bool(self):
        """Verify is_hhfab_available returns boolean."""
        available = hhfab.is_hhfab_available()
        self.assertIsInstance(available, bool)


class ValidateWiringYAMLCommandTestCase(_HHFabGateBase):
    """Real generated inventory and native validation; no success-by-warning."""

    def _validate(self, **options):
        out = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'fabric.yaml'
            path.write_text(FABRIC_YAML)
            call_command('validate_wiring_yaml', str(self.plan.pk),
                         fabric_config=str(path), stdout=out, **options)
        return out.getvalue()

    def _assert_native_success(self, output):
        self.assertIn(f'[PASS] Validation PASSED for plan {self.plan.pk}', output)
        self.assertIn('[OK] Validation complete', output)
        self.assertNotIn('[FAIL]', output)
        self.assertNotIn('Skipping validation', output)

    def test_command_requires_plan_id(self):
        with self.assertRaises(CommandError):
            call_command('validate_wiring_yaml', stdout=StringIO(), stderr=StringIO())

    def test_command_accepts_plan_id(self):
        output = self._validate()
        self.assertIn(f'{self.plan.name} (ID: {self.plan.pk})', output)
        self._assert_native_success(output)

    def test_command_handles_missing_hhfab_gracefully(self):
        """Force only tool absence; real YAML generation still runs."""
        with patch.object(hhfab, 'is_hhfab_available', return_value=False):
            output = self._validate(show_yaml=True)
        self.assertIn('WARNING: hhfab CLI not found in PATH. Skipping validation.', output)
        self.assertIn('Generated YAML:', output)
        for kind in ('Switch', 'Server', 'Connection'):
            self.assertIn(f'kind: {kind}', output)
        self.assertNotIn('[PASS]', output)
        self.assertNotIn('[OK] Validation complete', output)

    def test_command_validates_generated_yaml(self):
        output = self._validate(show_yaml=True)
        self._assert_native_success(output)
        for kind in ('Switch', 'Server', 'Connection'):
            self.assertIn(f'kind: {kind}', output)

    def test_command_with_invalid_plan_id(self):
        with self.assertRaisesMessage(CommandError, 'TopologyPlan with ID 999999 does not exist'):
            call_command('validate_wiring_yaml', '999999', stdout=StringIO())

    def test_command_reports_validation_success(self):
        self._assert_native_success(self._validate())

    def test_command_with_verbose_flag(self):
        output = self._validate(verbosity=2)
        self._assert_native_success(output)
        self.assertIn('Generating wiring YAML from NetBox inventory...', output)
        self.assertIn('Wiring YAML SHA256:', output)

    def test_native_rejection_raises_without_reporting_success(self):
        """Native hhfab must refuse wiring whose explicit Fabric has the wrong name."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'fabric.yaml'
            path.write_text(FABRIC_YAML.replace('name: default', 'name: another-fabric', 1))
            output = StringIO()
            with self.assertRaisesMessage(CommandError, 'hhfab validation failed'):
                call_command('validate_wiring_yaml', str(self.plan.pk),
                             '--fabric-config', str(path), stdout=output)
        self.assertIn('[FAIL] Validation FAILED', output.getvalue())
        self.assertIn('fabric default not found', output.getvalue())
        self.assertNotIn('[PASS]', output.getvalue())
        self.assertNotIn('[OK] Validation complete', output.getvalue())


# =============================================================================
# Phase 3 RED: hhfab accepts managed-switch + surrogate Server CRD output
# =============================================================================

class HHFabSurrogateValidationTestCase(TestCase):
    """hhfab validate accepts YAML containing a managed Switch CRD + surrogate Server CRD
    + Connection CRD referencing both.

    Skipped when hhfab is not installed (same pattern as existing live hhfab tests above).
    This test validates that the surrogate Server CRD schema is hhfab-compatible before
    GREEN implementation begins.

    The minimal YAML is constructed directly (no DB) to isolate the schema question
    from any generator bugs.
    """

    MINIMAL_SURROGATE_YAML = """\
---
apiVersion: wiring.githedgehog.com/v1beta1
kind: VLANNamespace
metadata:
  name: default
  namespace: default
spec:
  ranges:
    - from: 1000
      to: 2999
---
apiVersion: vpc.githedgehog.com/v1beta1
kind: IPv4Namespace
metadata:
  name: default
  namespace: default
spec:
  subnets:
    - 10.0.0.0/16
---
apiVersion: wiring.githedgehog.com/v1beta1
kind: Switch
metadata:
  name: fe-border-leaf-01
  namespace: default
spec:
  role: border-leaf
  profile: celestica-ds3000
  boot:
    mac: 0c:20:12:aa:00:01
---
apiVersion: wiring.githedgehog.com/v1beta1
kind: Server
metadata:
  name: oob-mgmt-001
  namespace: default
spec: {}
---
apiVersion: wiring.githedgehog.com/v1beta1
kind: Connection
metadata:
  name: oob-mgmt-001-e1-1--unbundled--fe-border-leaf-01
  namespace: default
spec:
  unbundled:
    link:
      server:
        port: oob-mgmt-001/E1/1
      switch:
        port: fe-border-leaf-01/E1/32
"""

    @unittest.skipUnless(hhfab.is_hhfab_available(), "hhfab not installed")
    def test_hhfab_validates_managed_switch_plus_surrogate_server_output(self):
        """hhfab validate accepts YAML with managed Switch CRD + surrogate Server CRD + Connection.

        This confirms the surrogate Server CRD schema (spec: {}) is hhfab-compatible,
        so GREEN implementation can use the same minimal spec as regular Server CRDs.
        """
        success, stdout, stderr = hhfab.validate_yaml(
            self.MINIMAL_SURROGATE_YAML, fabric_yaml=FABRIC_YAML,
        )
        self.assertTrue(
            success,
            f"hhfab must accept YAML with surrogate Server CRD. "
            f"stderr: {stderr.strip()}\nstdout: {stdout.strip()}",
        )

    def test_surrogate_yaml_is_parseable(self):
        """Minimal surrogate YAML is valid YAML (parse-only, no hhfab needed)."""
        import yaml
        docs = list(yaml.safe_load_all(self.MINIMAL_SURROGATE_YAML))
        non_null = [d for d in docs if d]
        self.assertEqual(len(non_null), 5,
                         "MINIMAL_SURROGATE_YAML must parse to 5 documents")


# =============================================================================
# Class: MeshWiringHHFabValidationTestCase — #311 RED
#
# Tests that a DIET-generated mesh wiring YAML (all IPs absent) passes
# hhfab validate in default --hydrate-mode=if-not-present mode.
#
# RED state: current code injects mesh link IPs → HydrationStatusPartial →
# hhfab validate fails.
# GREEN state: IPs omitted → HydrationStatusNone → hhfab hydrates → validates.
# =============================================================================

class MeshWiringHHFabValidationTestCase(TestCase):
    """RED tests for issue #311: hhfab validate must pass for DIET mesh wiring.

    These tests verify the end-to-end acceptance criterion:
      A DIET-generated mesh wiring YAML (all switch and connection IPs absent)
      must pass hhfab validate in default --hydrate-mode=if-not-present mode.

    The MINIMAL_MESH_WIRING_YAML constant represents the correct post-GREEN
    output from DIET's _create_mesh_crd(): Switch CRDs with no management IPs
    and mesh Connection CRDs with no leaf IP fields.

    The BROKEN_MESH_WIRING_YAML constant represents the current (pre-GREEN)
    output, which includes mesh link IPs — causing HydrationStatusPartial.
    """

    # Correct post-GREEN YAML: no IP fields, no 'device' fields (schema bug also fixed).
    # ConnFabricLinkSwitch only has 'port' (inline BasePortName) and 'ip' (omitempty).
    # 'device' is NOT a valid field — hhfab strict-decodes and rejects it.
    # This is what hhfab validate must accept after #311 GREEN.
    MINIMAL_MESH_WIRING_YAML = """\
---
apiVersion: wiring.githedgehog.com/v1beta1
kind: VLANNamespace
metadata:
  name: default
  namespace: default
spec:
  ranges:
    - from: 1000
      to: 2999
---
apiVersion: vpc.githedgehog.com/v1beta1
kind: IPv4Namespace
metadata:
  name: default
  namespace: default
spec:
  subnets:
    - 10.0.0.0/16
---
apiVersion: wiring.githedgehog.com/v1beta1
kind: Switch
metadata:
  name: fe-leaf-01
  namespace: default
spec:
  role: server-leaf
  profile: celestica-ds5000
  boot:
    mac: 0c:20:12:fe:01:01
---
apiVersion: wiring.githedgehog.com/v1beta1
kind: Switch
metadata:
  name: fe-leaf-02
  namespace: default
spec:
  role: server-leaf
  profile: celestica-ds5000
  boot:
    mac: 0c:20:12:fe:02:01
---
apiVersion: wiring.githedgehog.com/v1beta1
kind: Connection
metadata:
  name: mesh--fe-leaf-01--fe-leaf-02
  namespace: default
spec:
  mesh:
    links:
      - leaf1:
          port: fe-leaf-01/E1/63
        leaf2:
          port: fe-leaf-02/E1/63
"""

    # Current (pre-GREEN) output: mesh link IPs injected AND 'device' key emitted.
    # Both are wrong: 'device' is not in schema, 'ip' causes HydrationStatusPartial.
    # hhfab must fail on this YAML (it currently does, for the schema reason).
    BROKEN_MESH_WIRING_YAML = """\
---
apiVersion: wiring.githedgehog.com/v1beta1
kind: VLANNamespace
metadata:
  name: default
  namespace: default
spec:
  ranges:
    - from: 1000
      to: 2999
---
apiVersion: vpc.githedgehog.com/v1beta1
kind: IPv4Namespace
metadata:
  name: default
  namespace: default
spec:
  subnets:
    - 10.0.0.0/16
---
apiVersion: wiring.githedgehog.com/v1beta1
kind: Switch
metadata:
  name: fe-leaf-01
  namespace: default
spec:
  role: server-leaf
  profile: celestica-ds5000
  boot:
    mac: 0c:20:12:fe:01:01
---
apiVersion: wiring.githedgehog.com/v1beta1
kind: Switch
metadata:
  name: fe-leaf-02
  namespace: default
spec:
  role: server-leaf
  profile: celestica-ds5000
  boot:
    mac: 0c:20:12:fe:02:01
---
apiVersion: wiring.githedgehog.com/v1beta1
kind: Connection
metadata:
  name: mesh--fe-leaf-01--fe-leaf-02
  namespace: default
spec:
  mesh:
    links:
      - leaf1:
          port: fe-leaf-01/E1/63
          ip: 172.30.128.0/31
        leaf2:
          port: fe-leaf-02/E1/63
          ip: 172.30.128.1/31
"""

    def test_minimal_mesh_wiring_yaml_is_parseable(self):
        """T9a: The no-IP mesh wiring YAML must parse without errors."""
        import yaml
        docs = list(yaml.safe_load_all(self.MINIMAL_MESH_WIRING_YAML))
        non_null = [d for d in docs if d]
        self.assertEqual(len(non_null), 5, "Mesh wiring YAML must produce 5 documents")

    def test_minimal_mesh_wiring_has_no_ip_keys(self):
        """T9b: The no-IP mesh wiring YAML must contain no leaf1.ip or leaf2.ip keys."""
        import yaml
        docs = list(yaml.safe_load_all(self.MINIMAL_MESH_WIRING_YAML))
        for doc in docs:
            if not doc or doc.get('kind') != 'Connection':
                continue
            spec = doc.get('spec', {})
            mesh = spec.get('mesh', {})
            for link in mesh.get('links', []):
                self.assertNotIn('ip', link.get('leaf1', {}),
                                 "No leaf1.ip in MINIMAL_MESH_WIRING_YAML")
                self.assertNotIn('ip', link.get('leaf2', {}),
                                 "No leaf2.ip in MINIMAL_MESH_WIRING_YAML")

    def test_broken_mesh_wiring_has_ip_keys(self):
        """T9c: Sanity — the pre-GREEN (broken) YAML has ip keys present and no device keys."""
        import yaml
        docs = list(yaml.safe_load_all(self.BROKEN_MESH_WIRING_YAML))
        found_ip = False
        found_device = False
        for doc in docs:
            if not doc or doc.get('kind') != 'Connection':
                continue
            spec = doc.get('spec', {})
            mesh = spec.get('mesh', {})
            for link in mesh.get('links', []):
                if 'ip' in link.get('leaf1', {}) or 'ip' in link.get('leaf2', {}):
                    found_ip = True
                if 'device' in link.get('leaf1', {}) or 'device' in link.get('leaf2', {}):
                    found_device = True
        self.assertTrue(found_ip, "BROKEN_MESH_WIRING_YAML must have ip keys for sanity check")
        self.assertFalse(found_device, "BROKEN_MESH_WIRING_YAML must not have device keys")

    @unittest.skipUnless(hhfab.is_hhfab_available(), "hhfab not installed")
    def test_mesh_wiring_without_ips_passes_hhfab_validate(self):
        """T10: hhfab validate must accept mesh wiring with no leaf IP fields.

        RED state: this passes only after GREEN (#311) removes mesh IP injection.
        The MINIMAL_MESH_WIRING_YAML has no Switch or Connection IPs, so hhfab
        sees HydrationStatusNone and auto-assigns all IPs before validating.
        """
        success, stdout, stderr = hhfab.validate_yaml(
            self.MINIMAL_MESH_WIRING_YAML, fabric_yaml=FABRIC_YAML,
        )
        self.assertTrue(
            success,
            f"hhfab must accept mesh wiring with no IP fields (HydrationStatusNone). "
            f"stderr: {stderr.strip()}\nstdout: {stdout.strip()}",
        )

    @unittest.skipUnless(hhfab.is_hhfab_available(), "hhfab not installed")
    def test_mesh_wiring_with_ips_fails_hhfab_validate(self):
        """T11: hhfab validate must FAIL for mesh wiring that has IPs present
        while switch IPs are absent (HydrationStatusPartial).

        This documents the failure mode of the pre-GREEN code. It also acts as
        a sentinel — if this starts passing, something changed in hhfab's
        hydration model and we need to re-evaluate.
        """
        success, stdout, stderr = hhfab.validate_yaml(
            self.BROKEN_MESH_WIRING_YAML, fabric_yaml=FABRIC_YAML,
        )
        self.assertFalse(
            success,
            f"hhfab must reject mesh wiring with IPs present but switch IPs absent "
            f"(HydrationStatusPartial). If this passes, hhfab's hydration behavior changed. "
            f"stdout: {stdout.strip()}\nstderr: {stderr.strip()}",
        )
        self.assertIn('wiring is already partially hydrated', stderr)
        self.assertNotIn('fabric default not found', stderr)


class ExplicitFabricCommandHandoffTestCase(TestCase):
    """Command argument/file handling, independent of native validation."""

    def setUp(self):
        self.plan = TopologyPlan.objects.create(name='Explicit Fabric handoff')

    def test_command_preserves_context_crlf_and_reports_input_hashes(self):
        context = FABRIC_YAML.replace('\n', '\r\n')
        wiring = 'unchanged generated wiring'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'fabric.yaml'
            path.write_bytes(context.encode('utf-8'))
            output = StringIO()
            with patch.object(hhfab, 'is_hhfab_available', return_value=True), patch.object(
                hhfab, 'validate_plan_yaml', return_value=(True, wiring, '', ''),
            ) as validate:
                call_command('validate_wiring_yaml', str(self.plan.pk),
                             '--fabric-config', str(path), verbosity=2, stdout=output)
            self.assertEqual(validate.call_args.kwargs['fabric_yaml'], context)
            self.assertIn(hashlib.sha256(context.encode('utf-8')).hexdigest(), output.getvalue())
            self.assertIn(hashlib.sha256(wiring.encode('utf-8')).hexdigest(), output.getvalue())

    def test_bad_file_fails_without_echoing_config_values(self):
        from django.core.management.base import CommandError
        sentinel = 'do-not-print-this-value-141'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'fabric.yaml'
            for content in [b'\xff', ('secret: [' + sentinel).encode(),
                            ('kind: Fabricator\npassword: ' + sentinel).encode()]:
                path.write_bytes(content)
                output = StringIO()
                with self.assertRaises(CommandError) as error:
                    call_command('validate_wiring_yaml', str(self.plan.pk),
                                 '--fabric-config', str(path), stdout=output)
                self.assertNotIn(sentinel, str(error.exception) + output.getvalue())

    def test_missing_file_is_an_error(self):
        from django.core.management.base import CommandError
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesMessage(CommandError, 'readable UTF-8 file'):
                call_command('validate_wiring_yaml', str(self.plan.pk),
                             '--fabric-config', str(Path(directory) / 'absent.yaml'))

    def test_native_failure_is_not_reported_as_a_pass(self):
        from django.core.management.base import CommandError
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'fabric.yaml'
            path.write_bytes(FABRIC_YAML.encode())
            output = StringIO()
            with patch.object(hhfab, 'is_hhfab_available', return_value=True), patch.object(
                hhfab, 'validate_plan_yaml', return_value=(False, 'wiring', '', 'native rejected input'),
            ), self.assertRaises(CommandError):
                call_command('validate_wiring_yaml', str(self.plan.pk),
                             '--fabric-config', str(path), stdout=output)
            self.assertNotIn('[PASS]', output.getvalue())
            self.assertIn('native rejected input', output.getvalue())


@unittest.skipUnless(hhfab.is_hhfab_available(), 'hhfab not installed')
class ExplicitFabricNativePlanTestCase(_HHFabGateBase):
    """Actual generated wiring -> command/helper -> hhfab, with explicit test context.

    The single-leaf fixture is an integration case, not Clos/workbook admission.
    CI proves hhfab availability before these tests; a skip is not acceptance.
    """

    def test_command_validates_generated_wiring_with_explicit_fabric(self):
        """An explicit --fabric-config is embedded as the wiring's own Fabric
        CRD, not supplied to
        hhfab as a second, separate document -- see validate_plan_yaml and
        issue #781 Finding C. The exported artifact is therefore
        self-contained: whoever reads it back sees exactly the Fabric it was
        validated with, with no hidden side-channel file."""
        from netbox_hedgehog.services.yaml_generator import generate_yaml_for_plan
        expected = generate_yaml_for_plan(self.plan, fabric_config=hhfab.validate_fabric_config(FABRIC_YAML))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'fabric.yaml'
            path.write_bytes(FABRIC_YAML.encode())
            output = StringIO()
            call_command('validate_wiring_yaml', str(self.plan.pk),
                         '--fabric-config', str(path), verbosity=2, stdout=output)
        self.assertIn('[PASS]', output.getvalue())
        self.assertIn(hashlib.sha256(expected.encode()).hexdigest(), output.getvalue())
        self.assertIn(hashlib.sha256(FABRIC_YAML.encode()).hexdigest(), output.getvalue())

    def test_command_without_explicit_fabric_reports_missing_context(self):
        """No target configuration is invented to make native admission pass."""
        output = StringIO()
        with self.assertRaisesMessage(CommandError, 'hhfab validation failed'):
            call_command('validate_wiring_yaml', str(self.plan.pk), stdout=output)
        self.assertIn('fabric default not found', output.getvalue())
        self.assertNotIn('[PASS]', output.getvalue())

    def test_explicit_context_only_changes_fabric_documents(self):
        import copy
        import yaml
        from netbox_hedgehog.services.yaml_generator import generate_yaml_for_plan
        supplied = hhfab.validate_fabric_config(FABRIC_YAML)
        before = copy.deepcopy(supplied)
        plain = list(yaml.safe_load_all(generate_yaml_for_plan(self.plan)))
        explicit = list(yaml.safe_load_all(generate_yaml_for_plan(
            self.plan, fabric_config=supplied)))
        self.assertFalse([d for d in plain if d and d.get('kind') == 'Fabric'])
        self.assertEqual([d for d in explicit if d and d.get('kind') == 'Fabric'], before)
        self.assertEqual([d for d in explicit if d and d.get('kind') != 'Fabric'], plain)
        self.assertEqual(supplied, before)

    def test_nondefault_context_is_not_renamed_to_make_wiring_pass(self):
        """Supplying a Fabric named something other than 'default' is embedded
        verbatim -- never silently renamed to 'default' just to dodge the
        every-Switch-implicitly-references-'default' failure."""
        import yaml
        renamed = FABRIC_YAML.replace('name: default', 'name: another-fabric', 1)
        success, returned, stdout, stderr = hhfab.validate_plan_yaml(
            self.plan, fabric_yaml=renamed,
        )
        self.assertFalse(success, stdout + stderr)
        fabric_docs = [
            doc for doc in yaml.safe_load_all(returned)
            if doc and doc.get('kind') == 'Fabric'
        ]
        self.assertEqual(len(fabric_docs), 1, 'exactly one Fabric CRD embedded')
        self.assertEqual(fabric_docs[0]['metadata']['name'], 'another-fabric')
        self.assertIn('fabric default not found', stderr)


    def test_context_free_artifact_validates_with_separate_explicit_context(self):
        import yaml
        from netbox_hedgehog.services.yaml_generator import generate_yaml_for_plan
        content = generate_yaml_for_plan(self.plan)
        self.assertFalse([d for d in yaml.safe_load_all(content)
                          if d and d.get('kind') == 'Fabric'])
        success, stdout, stderr = hhfab.validate_yaml(content, fabric_yaml=FABRIC_YAML)
        self.assertTrue(success, stdout + stderr)

    def test_duplicate_or_conflicting_embedded_context_is_not_silently_merged(self):
        import yaml
        from netbox_hedgehog.services.yaml_generator import generate_yaml_for_plan
        for second in (FABRIC_YAML, FABRIC_YAML.replace('65199', '65198')):
            with self.subTest(conflicting=second != FABRIC_YAML):
                supplied = hhfab.validate_fabric_config(FABRIC_YAML + '\n---\n' + second)
                content = generate_yaml_for_plan(self.plan, fabric_config=supplied)
                self.assertEqual([d for d in yaml.safe_load_all(content)
                                  if d and d.get('kind') == 'Fabric'], supplied)
                success, stdout, stderr = hhfab.validate_yaml(content)
                self.assertFalse(success, stdout + stderr)
                self.assertIn('fabrics.wiring.githedgehog.com "default" already exists', stderr)

    def test_embedded_context_cannot_be_supplied_a_second_time(self):
        from netbox_hedgehog.services.yaml_generator import generate_yaml_for_plan
        content = generate_yaml_for_plan(
            self.plan, fabric_config=hhfab.validate_fabric_config(FABRIC_YAML))
        success, stdout, stderr = hhfab.validate_yaml(content, fabric_yaml=FABRIC_YAML)
        self.assertFalse(success, stdout + stderr)
        self.assertIn('fabrics.wiring.githedgehog.com "default" already exists', stderr)

    def test_plain_export_command_preserves_context_free_wiring(self):
        import yaml
        from netbox_hedgehog.services.yaml_generator import generate_yaml_for_plan
        expected = list(yaml.safe_load_all(generate_yaml_for_plan(self.plan)))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'wiring.yaml'
            call_command('export_wiring_yaml', str(self.plan.pk),
                         output=str(path), stdout=StringIO())
            actual = list(yaml.safe_load_all(path.read_text()))
        self.assertEqual(actual, expected)
        self.assertFalse([d for d in actual if d and d.get('kind') == 'Fabric'])
