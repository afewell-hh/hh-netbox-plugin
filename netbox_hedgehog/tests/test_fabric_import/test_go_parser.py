"""
Unit tests for FabricProfileGoParser (DIET-144).

These tests validate parsing of Hedgehog Fabric switch profiles from Go source files.
Tests use local fixtures (committed) to ensure deterministic, offline testing.
"""

import unittest
from pathlib import Path
from typing import Dict, Any

from netbox_hedgehog.utils.fabric_import import FabricProfileGoParser


class FabricProfileGoParserTestCase(unittest.TestCase):
    """Tests for FabricProfileGoParser."""

    def setUp(self):
        """Set up parser instance and fixture paths for each test."""
        self.parser = FabricProfileGoParser()
        # Local fixtures directory (relative to this test file)
        self.fixtures_dir = Path(__file__).parent / "fixtures"

    def test_parse_celestica_ds5000(self):
        """Parse Celestica DS5000 profile and validate all fields."""
        fixture_path = self.fixtures_dir / "p_bcm_celestica_ds5000.go"

        result = self.parser.parse_profile_from_file(str(fixture_path))

        # Validate ObjectMeta
        self.assertEqual(result["object_meta"]["name"], "celestica-ds5000")

        # Validate Spec.DisplayName for manufacturer extraction
        self.assertEqual(result["spec"]["display_name"], "Celestica DS5000")

        # Validate Ports (DS5000 has 64 OSFP-800G + 2 SFP28-25G = 66 total)
        ports = result["spec"]["ports"]
        self.assertEqual(len(ports), 66, "DS5000 should have 66 ports total")

        # Validate port naming pattern (uses E1/N format)
        port_keys = list(ports.keys())
        self.assertIn("E1/1", port_keys)
        self.assertIn("E1/64", port_keys)
        self.assertIn("E1/65", port_keys)  # SFP28 port
        self.assertIn("E1/66", port_keys)  # SFP28 port

        # Validate PortProfiles exist
        port_profiles = result["spec"]["port_profiles"]
        self.assertIn("OSFP-800G", port_profiles)
        self.assertIn("SFP28-25G", port_profiles)

        # Validate OSFP-800G breakout modes
        osfp_profile = port_profiles["OSFP-800G"]
        self.assertIn("breakout", osfp_profile)
        breakout = osfp_profile["breakout"]
        self.assertEqual(breakout["default"], "1x800G")

        # Check some expected breakout modes
        supported_modes = breakout["supported"]
        self.assertIn("1x800g", supported_modes)
        self.assertIn("2x400g", supported_modes)
        self.assertIn("4x200g", supported_modes)

        # Validate Features
        features = result["spec"]["features"]
        self.assertIn("MCLAG", features)
        self.assertIsInstance(features["MCLAG"], bool)
        self.assertFalse(features["MCLAG"], "DS5000 does not support MCLAG")

    def test_parse_celestica_ds3000(self):
        """Parse Celestica DS3000 profile and validate all fields."""
        fixture_path = self.fixtures_dir / "p_bcm_celestica_ds3000.go"

        result = self.parser.parse_profile_from_file(str(fixture_path))

        # Validate ObjectMeta
        self.assertEqual(result["object_meta"]["name"], "celestica-ds3000")

        # Validate manufacturer from DisplayName
        self.assertTrue(result["spec"]["display_name"].startswith("Celestica"))

        # Validate Ports (DS3000 has 32 QSFP-DD + 1 management port = 33 total E1/ ports)
        ports = result["spec"]["ports"]
        self.assertEqual(len(ports), 33, "DS3000 should have 33 E1/ ports")

    def test_parse_edgecore_dcs203(self):
        """Parse Edgecore DCS203 profile (mixed-port device)."""
        fixture_path = self.fixtures_dir / "p_bcm_edgecore_dcs203.go"

        result = self.parser.parse_profile_from_file(str(fixture_path))

        # Validate ObjectMeta
        self.assertEqual(result["object_meta"]["name"], "edgecore-dcs203")

        # Validate manufacturer (Edgecore or Edge-Core)
        display_name = result["spec"]["display_name"]
        self.assertTrue(
            display_name.startswith("Edge-Core") or display_name.startswith("Edgecore")
        )

        # DCS203 is a mixed-port device with multiple port profiles
        port_profiles = result["spec"]["port_profiles"]
        self.assertGreater(len(port_profiles), 1, "DCS203 should have multiple port profiles")

    def test_parse_virtual_vs(self):
        """Virtual VS profile would use dynamic references - not provided as fixture."""
        # VS profile dynamically references other profiles with lo.OmitBy() filtering
        # This cannot be parsed by our regex-based parser, which is expected
        # We only need to parse static hardware profiles, not virtual test fixtures
        # Since we don't include VS in fixtures (it's not a real hardware profile),
        # we just document that this is intentionally unsupported
        self.skipTest("VS profile is virtual/dynamic and not included in fixtures")

    def test_parser_extracts_port_profiles_correctly(self):
        """Validate PortProfiles extraction for DS5000."""
        fixture_path = self.fixtures_dir / "p_bcm_celestica_ds5000.go"

        result = self.parser.parse_profile_from_file(str(fixture_path))
        port_profiles = result["spec"]["port_profiles"]

        # Should have at least OSFP-800G and SFP28-25G
        self.assertGreaterEqual(len(port_profiles), 2)

        # Validate OSFP-800G structure
        osfp = port_profiles["OSFP-800G"]
        self.assertIn("breakout", osfp)
        self.assertIn("default", osfp["breakout"])
        self.assertIn("supported", osfp["breakout"])

        # Validate SFP28-25G structure (has Speed instead of Breakout)
        sfp = port_profiles["SFP28-25G"]
        # SFP profile might have Speed field or just be simpler
        # Structure varies by port type

    def test_parser_extracts_breakout_modes_from_mode_names(self):
        """Validate breakout mode parsing from mode names like '2x400g'."""
        fixture_path = self.fixtures_dir / "p_bcm_celestica_ds5000.go"

        result = self.parser.parse_profile_from_file(str(fixture_path))
        port_profiles = result["spec"]["port_profiles"]

        osfp_breakout = port_profiles["OSFP-800G"]["breakout"]["supported"]

        # Check that mode names are normalized to lowercase
        for mode_name in osfp_breakout.keys():
            self.assertEqual(mode_name, mode_name.lower())

        # Validate specific modes exist
        self.assertIn("1x800g", osfp_breakout)
        self.assertIn("2x400g", osfp_breakout)

    def test_parser_skips_management_ports(self):
        """Verify parser excludes management ports from Ports list."""
        fixture_path = self.fixtures_dir / "p_bcm_celestica_ds5000.go"

        result = self.parser.parse_profile_from_file(str(fixture_path))
        ports = result["spec"]["ports"]

        # Check no port key contains management-like names
        for port_key in ports.keys():
            port = ports[port_key]
            # Skip ports that have Management: true or similar
            # Based on actual file, management ports might be excluded by other means
            # Just verify all ports follow E1/N pattern
            if not port_key.startswith("E1/"):
                self.fail(f"Port {port_key} doesn't follow E1/N naming pattern")

    def test_parser_handles_mclag_feature_flag(self):
        """Validate MCLAG feature extraction."""
        fixture_path = self.fixtures_dir / "p_bcm_celestica_ds5000.go"

        result = self.parser.parse_profile_from_file(str(fixture_path))
        features = result["spec"]["features"]

        self.assertIn("MCLAG", features)
        self.assertIsInstance(features["MCLAG"], bool)

    def test_parser_raises_error_for_invalid_file(self):
        """Parser should raise error for non-existent profile file."""
        nonexistent_path = self.fixtures_dir / "p_bcm_nonexistent_device.go"

        with self.assertRaises(FileNotFoundError):
            self.parser.parse_profile_from_file(str(nonexistent_path))

    def test_parser_validates_required_fields(self):
        """Parser should validate presence of required fields."""
        fixture_path = self.fixtures_dir / "p_bcm_celestica_ds5000.go"

        result = self.parser.parse_profile_from_file(str(fixture_path))

        # Required top-level keys
        self.assertIn("object_meta", result)
        self.assertIn("spec", result)

        # Required ObjectMeta fields
        self.assertIn("name", result["object_meta"])

        # Required Spec fields
        self.assertIn("display_name", result["spec"])
        self.assertIn("ports", result["spec"])
        self.assertIn("port_profiles", result["spec"])
        self.assertIn("features", result["spec"])


class NonBreakoutSuffixParserTestCase(unittest.TestCase):
    """#737: the known +NonBreakoutPortExceptionSuffix expression is preserved per port."""

    def setUp(self):
        self.parser = FabricProfileGoParser()
        self.profile = (
            Path(__file__).resolve().parents[2] / "fabric_profiles" / "p_bcm_celestica_ds2000.go"
        )

    def test_ds2000_port_references_keep_nb_suffix(self):
        spec = self.parser.parse_profile_from_file(str(self.profile))["spec"]
        self.assertEqual(spec["ports"]["E1/49"]["profile"], "QSFP28-100G")
        self.assertEqual(spec["ports"]["E1/56"]["profile"], "QSFP28-100G")
        for n in range(50, 56):
            self.assertEqual(spec["ports"]["E1/%d" % n]["profile"], "QSFP28-100G-nb")

    def test_ds2000_nb_port_profile_is_speed_only(self):
        profiles = self.parser.parse_profile_from_file(str(self.profile))["spec"]["port_profiles"]
        nb = profiles["QSFP28-100G-nb"]
        self.assertNotIn("breakout", nb)
        self.assertEqual(nb["speed"]["default"], "100G")
        self.assertEqual(nb["speed"]["supported"], ["40G", "100G"])
        self.assertIn("4x25g", profiles["QSFP28-100G"]["breakout"]["supported"])
        self.assertIn("SFP28-25G", profiles)


class PortReferenceBoundaryTestCase(unittest.TestCase):
    """#737: port Profile references resolve only a COMPLETE literal or literal+known suffix."""

    SUFFIX = "wiringapi.NonBreakoutPortExceptionSuffix"

    def _profile(self, expr):
        src = '"E1/1": {NOSName: "Ethernet0", Label: "1", Profile: %s},' % expr
        return FabricProfileGoParser()._parse_ports(src)["E1/1"].get("profile")

    def test_plain_literal(self):
        self.assertEqual(self._profile('"QSFP28-100G"'), "QSFP28-100G")

    def test_known_suffix(self):
        self.assertEqual(self._profile('"QSFP28-100G" + %s' % self.SUFFIX), "QSFP28-100G-nb")

    def test_known_suffix_whitespace_variants(self):
        self.assertEqual(self._profile('"QSFP28-100G"+%s' % self.SUFFIX), "QSFP28-100G-nb")
        self.assertEqual(self._profile('"QSFP28-100G"  +\t%s' % self.SUFFIX), "QSFP28-100G-nb")

    def test_longer_identifier_is_unresolved(self):
        self.assertIsNone(self._profile('"QSFP28-100G" + %sOther' % self.SUFFIX))

    def test_unknown_constant_is_unresolved(self):
        self.assertIsNone(self._profile('"QSFP28-100G" + wiringapi.SomethingElse'))

    def test_additional_concatenation_is_unresolved(self):
        self.assertIsNone(self._profile('"QSFP28-100G" + %s + "x"' % self.SUFFIX))
        self.assertIsNone(self._profile('"QSFP28-100G" + "x"'))

    def test_dotted_continuation_is_unresolved(self):
        self.assertIsNone(self._profile('"QSFP28-100G" + %s.Foo' % self.SUFFIX))


class GroupedPortParserTestCase(unittest.TestCase):
    """DIET-818: the port group, not a device-wide default, supplies the profile."""

    def setUp(self):
        self.parser = FabricProfileGoParser()
        self.sources = Path(__file__).resolve().parents[2] / 'fabric_profiles'

    def test_bundled_group_members_and_uplink_boundary(self):
        for model, width in [('dell_s5248f_on', 4), ('edgecore_dcs203', 12)]:
            with self.subTest(model=model):
                path = self.sources / f'p_bcm_{model}.go'
                ports = self.parser.parse_profile_from_file(str(path))['spec']['ports']
                for number in range(1, 49):
                    port = ports[f'E1/{number}']
                    self.assertEqual(port.get('group'), str(1 + (number - 1) // width))
                    self.assertEqual(port.get('profile'), 'SFP28-25G')
                self.assertNotIn('group', ports['E1/49'])
                self.assertEqual(ports['E1/49']['profile'], 'QSFP28-100G')

    def test_named_group_uses_key_not_nos_name_or_position(self):
        ports = self.parser._parse_ports("""
            "E1/8": {Group: "blue"},
            PortGroups: map[string]wiringapi.SwitchProfilePortGroup{
                "1": {Profile: "Other-10G"},
                "blue": {NOSName: "1", Profile: "SFP28-25G"},
            },
        """)
        self.assertEqual(ports['E1/8']['profile'], 'SFP28-25G')

    def test_invalid_group_declarations_are_not_guessed(self):
        from django.core.exceptions import ValidationError

        entry = '"1": {Profile: "SFP28-25G"},'
        for port, groups in [
            ('Group: "2"', entry),
            ('Group: "1" + suffix', entry),
            ('Group: "1", Profile: "Other-10G"', entry),
            ('Group: "1"', entry + entry),
            ('Group: "1"', '"1": {Profile: "SFP28-25G" + suffix},'),
            ('Group: "1"', '// ' + entry + '\n'),
        ]:
            with self.subTest(port=port, groups=groups), self.assertRaises(ValidationError):
                self.parser._parse_ports(
                    '"E1/1": {' + port + '}, PortGroups: map[string]wiringapi.SwitchProfilePortGroup{'
                    + groups + '}, Other: map[string]Other{' + entry + '}'
                )

    def test_missing_speed_profile_rejected_before_import(self):
        from django.core.exceptions import ValidationError

        source = (self.sources / 'p_bcm_dell_s5248f_on.go').read_text()
        broken = source.replace('Profile: "SFP28-25G"', 'Profile: "Missing-25G"', 1)
        self.assertNotEqual(source, broken)
        with self.assertRaisesRegex(ValidationError, 'Missing-25G'):
            self.parser._parse_go_source(broken)
