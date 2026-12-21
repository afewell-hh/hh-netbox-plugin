"""
Regression tests for DIET-448 and DIET-556: canonical switch inventory bootstrap.

Verifies that load_diet_reference_data (without --skip-switch-profile-import)
deterministically produces the correct Hedgehog switch inventory and that
populate_transceiver_bays can subsequently operate on that inventory.

Gate 1 — canonical bootstrap path is explicit and defendable.
Gate 2 — no dual-source DS5000 mapping drift remains.
Gate 3 — seeded-catalog tests are green.
"""

from io import StringIO
from pathlib import Path

from django.core.management import call_command
from django.test import TestCase

from dcim.models import DeviceType, InterfaceTemplate, Manufacturer, ModuleBayTemplate, ModuleType, ModuleTypeProfile

from netbox_hedgehog.models.topology_planning import BreakoutOption, DeviceTypeExtension

# ── DIET-569: Complete supported-switch library contract ─────────────────────
#
# REQUIRED_SWITCH_SLUGS is the exact set of 21 switch DeviceType slugs that
# load_diet_reference_data must produce.  Tests assert membership (all 21 present)
# and count (== 21); extras tolerated.
#
# Slug sources:
#   BCM hardware   — parsed from p_bcm_*.go files in fabric_profiles/
#   CLSP hardware  — parsed from p_clsp_*.go files in fabric_profiles/
#   alias          — supermicro-sse-c4632sb defined in ALIAS_PROFILES, source file
#                    p_bcm_supermicro_sse_c4632.go
#   virtual        — vs, vs-clsp from FabricProfileImporter.VIRTUAL_SWITCH_PROFILES
#   static mgmt    — celestica-es1000 from seed_management_switch_device_types()
REQUIRED_SWITCH_SLUGS = frozenset([
    # BCM hardware (13)
    "celestica-ds2000",
    "celestica-ds3000",
    "celestica-ds4000",
    "celestica-ds4101",
    "celestica-ds5000",
    "dell-s5232f-on",
    "dell-s5248f-on",
    "dell-z9332f-on",
    "edgecore-dcs203",
    "edgecore-dcs204",
    "edgecore-dcs501",
    "edgecore-eps203",
    "supermicro-sse-c4632sb",
    # CLSP hardware (5)
    "celestica-ds2000-clsp",
    "celestica-ds3000-clsp",
    "celestica-ds4000-clsp",
    "celestica-ds4101-clsp",
    "celestica-ds5000-clsp",
    # Virtual (2) — seeded via VIRTUAL_SWITCH_PROFILES, not .go files
    "vs",
    "vs-clsp",
    # Static management (1) — seeded via seed_management_switch_device_types()
    "celestica-es1000",
])

# All 18 hardware .go files that must be present in fabric_profiles/.
# p_bcm_vs.go and p_clsp_vs.go are intentionally absent: virtual profiles
# are defined in VIRTUAL_SWITCH_PROFILES (Python), not parsed from Go files.
EXPECTED_BUNDLED_PROFILE_FILES = frozenset([
    "p_bcm_celestica_ds2000.go",
    "p_bcm_celestica_ds3000.go",
    "p_bcm_celestica_ds4000.go",
    "p_bcm_celestica_ds4101.go",
    "p_bcm_celestica_ds5000.go",
    "p_bcm_dell_s5232f_on.go",
    "p_bcm_dell_s5248f_on.go",
    "p_bcm_dell_z9332f_on.go",
    "p_bcm_edgecore_dcs203.go",
    "p_bcm_edgecore_dcs204.go",
    "p_bcm_edgecore_dcs501.go",
    "p_bcm_edgecore_eps203.go",
    "p_bcm_supermicro_sse_c4632.go",
    "p_clsp_celestica_ds2000.go",
    "p_clsp_celestica_ds3000.go",
    "p_clsp_celestica_ds4000.go",
    "p_clsp_celestica_ds4101.go",
    "p_clsp_celestica_ds5000.go",
])


class CanonicalSwitchInventoryTestCase(TestCase):
    """
    Gate 1+2: load_diet_reference_data (no --skip flag) must produce the
    profile-backed celestica-ds5000 DeviceType with correct interface types.
    """

    def _seed(self):
        call_command("load_diet_reference_data", stdout=StringIO())

    def test_canonical_ds5000_slug_exists(self):
        """load_diet_reference_data creates celestica-ds5000 (canonical slug)."""
        self._seed()
        self.assertTrue(
            DeviceType.objects.filter(slug="celestica-ds5000").exists(),
            "Expected profile-backed DeviceType with slug 'celestica-ds5000'",
        )

    def test_canonical_ds5000_has_osfp_interface_templates(self):
        """celestica-ds5000 OSFP ports must be 800gbase-x-osfp, not qsfpdd."""
        self._seed()
        dt = DeviceType.objects.get(slug="celestica-ds5000")
        osfp_templates = InterfaceTemplate.objects.filter(
            device_type=dt, type="800gbase-x-osfp"
        )
        self.assertEqual(
            osfp_templates.count(),
            64,
            "celestica-ds5000 must have exactly 64 OSFP interface templates "
            "(E1/1–E1/64, type=800gbase-x-osfp)",
        )

    def test_canonical_ds5000_has_no_qsfpdd_templates(self):
        """
        Regression guard (Gate 2): no qsfpdd templates on celestica-ds5000.

        The legacy seed_diet_device_types command hardcoded 800gbase-x-qsfpdd.
        The canonical import_fabric_profiles path maps OSFP-800G → 800gbase-x-osfp.
        This test ensures the drift is gone.
        """
        self._seed()
        dt = DeviceType.objects.get(slug="celestica-ds5000")
        wrong = InterfaceTemplate.objects.filter(
            device_type=dt, type="800gbase-x-qsfpdd"
        )
        self.assertEqual(
            wrong.count(),
            0,
            f"celestica-ds5000 must not have 800gbase-x-qsfpdd templates; "
            f"found {wrong.count()} wrong-type template(s): "
            f"{list(wrong.values_list('name', 'type'))}",
        )

    def test_canonical_ds5000_osfp_port_names(self):
        """celestica-ds5000 OSFP templates are named E1/1 through E1/64."""
        self._seed()
        dt = DeviceType.objects.get(slug="celestica-ds5000")
        osfp_names = set(
            InterfaceTemplate.objects.filter(
                device_type=dt, type="800gbase-x-osfp"
            ).values_list("name", flat=True)
        )
        for n in range(1, 65):
            self.assertIn(
                f"E1/{n}",
                osfp_names,
                f"Expected OSFP template E1/{n} on celestica-ds5000",
            )

    def test_canonical_ds5000_is_idempotent(self):
        """Running load_diet_reference_data twice does not duplicate templates."""
        self._seed()
        self._seed()
        dt = DeviceType.objects.get(slug="celestica-ds5000")
        osfp_count = InterfaceTemplate.objects.filter(
            device_type=dt, type="800gbase-x-osfp"
        ).count()
        self.assertEqual(
            osfp_count,
            64,
            f"Double-seed must not duplicate templates; expected 64, got {osfp_count}",
        )

    def test_legacy_ds5000_slug_is_not_created_by_reference_data(self):
        """
        The legacy 'ds5000' slug (from seed_diet_device_types) must NOT be
        created by load_diet_reference_data.

        Django TestCase already provides a clean DB per test — the previous
        pre-purge (DeviceType.objects.all().delete()) was masking the real
        coexistence scenario.  See LegacyMigrationCoexistenceTestCase for
        tests that exercise the real path where stale rows exist beforehand.
        """
        self._seed()
        self.assertFalse(
            DeviceType.objects.filter(slug="ds5000").exists(),
            "load_diet_reference_data must not create the legacy 'ds5000' slug",
        )


class ProfileBackedDeviceTypeNormalizationTestCase(TestCase):
    """
    Profile-backed switch DeviceTypes must use the profile slug as their model.

    Historical bootstrap runs preserved some human-readable model values on
    slug-matched dynamic switch rows. load_diet_reference_data must normalize
    those rows back to the canonical dynamic-switch naming convention.
    """

    def test_stale_human_readable_ds2000_model_is_normalized_on_bootstrap(self):
        """celestica-ds2000 should not remain as 'Celestica DS2000' after bootstrap."""
        celestica, _ = Manufacturer.objects.get_or_create(
            name="Celestica", defaults={"slug": "celestica"}
        )
        dt, _ = DeviceType.objects.get_or_create(
            manufacturer=celestica,
            slug="celestica-ds2000",
            defaults={"model": "celestica-ds2000"},
        )
        dt.model = "Celestica DS2000"
        dt.save(update_fields=["model"])

        call_command("load_diet_reference_data", stdout=StringIO())

        dt = DeviceType.objects.get(slug="celestica-ds2000")
        self.assertEqual(
            dt.model,
            "celestica-ds2000",
            "Profile-backed celestica-ds2000 must be normalized to the canonical "
            "slug-style model name during bootstrap",
        )


class SwitchBayPopulationTestCase(TestCase):
    """
    Gate 3: populate_transceiver_bays works against the seeded DS5000 path.
    """

    def test_populate_bays_after_seed(self):
        """
        After load_diet_reference_data + populate_transceiver_bays,
        celestica-ds5000 must have 66 ModuleBayTemplates — one per
        InterfaceTemplate (64 OSFP E1/1–E1/64 + 2 SFP28 E1/65–E1/66).
        """
        call_command("load_diet_reference_data", stdout=StringIO())
        call_command("populate_transceiver_bays", verbosity=0)

        dt = DeviceType.objects.get(slug="celestica-ds5000")
        bays = ModuleBayTemplate.objects.filter(device_type=dt)
        self.assertEqual(
            bays.count(),
            66,
            f"celestica-ds5000 must have 66 ModuleBayTemplates after populate "
            f"(64 OSFP + 2 SFP28); got {bays.count()}",
        )
        bay_names = set(bays.values_list("name", flat=True))
        # Verify all 64 OSFP bays are present (these are the ones used for
        # transceiver placement in generation)
        for n in range(1, 65):
            self.assertIn(
                f"E1/{n}",
                bay_names,
                f"Expected ModuleBayTemplate E1/{n} on celestica-ds5000",
            )
        # SFP28 management uplink bays also present
        self.assertIn("E1/65", bay_names)
        self.assertIn("E1/66", bay_names)

    def test_populate_bays_is_idempotent(self):
        """populate_transceiver_bays twice does not create duplicate bays."""
        call_command("load_diet_reference_data", stdout=StringIO())
        call_command("populate_transceiver_bays", verbosity=0)
        call_command("populate_transceiver_bays", verbosity=0)

        dt = DeviceType.objects.get(slug="celestica-ds5000")
        self.assertEqual(
            ModuleBayTemplate.objects.filter(device_type=dt).count(),
            66,
            "Double populate_transceiver_bays must not duplicate ModuleBayTemplates",
        )


class PurgeAndReseedRoundTripTestCase(TestCase):
    """
    Gate 4: purge → reseed recreates the canonical switch inventory.

    Simulates reset_local_dev.sh --purge-inventory followed by
    load_diet_reference_data.
    """

    def test_purge_and_reseed_recreates_canonical_ds5000(self):
        """Purge all inventory, reseed, and verify celestica-ds5000 is correct."""
        # Initial seed
        call_command("load_diet_reference_data", stdout=StringIO())

        # Simulate --purge-inventory: delete ModuleType first (FK protected),
        # then ModuleTypeProfile, then DeviceType / Manufacturer
        ModuleType.objects.all().delete()
        ModuleTypeProfile.objects.all().delete()
        DeviceType.objects.all().delete()

        self.assertFalse(
            DeviceType.objects.filter(slug="celestica-ds5000").exists(),
            "Purge should remove celestica-ds5000",
        )

        # Reseed
        call_command("load_diet_reference_data", stdout=StringIO())

        dt = DeviceType.objects.filter(slug="celestica-ds5000").first()
        self.assertIsNotNone(dt, "celestica-ds5000 must be recreated after purge + reseed")

        osfp_count = InterfaceTemplate.objects.filter(
            device_type=dt, type="800gbase-x-osfp"
        ).count()
        self.assertEqual(
            osfp_count,
            64,
            f"Reseeded celestica-ds5000 must have 64 OSFP templates; got {osfp_count}",
        )

    def test_purge_and_reseed_then_populate_bays(self):
        """Full round trip: purge → reseed → populate_transceiver_bays."""
        call_command("load_diet_reference_data", stdout=StringIO())

        ModuleType.objects.all().delete()
        ModuleTypeProfile.objects.all().delete()
        DeviceType.objects.all().delete()

        call_command("load_diet_reference_data", stdout=StringIO())
        call_command("populate_transceiver_bays", verbosity=0)

        dt = DeviceType.objects.get(slug="celestica-ds5000")
        self.assertEqual(
            ModuleBayTemplate.objects.filter(device_type=dt).count(),
            66,
            "Full purge→reseed→populate round trip must produce 66 bays "
            "(64 OSFP + 2 SFP28) on celestica-ds5000",
        )


class LegacyMigrationCoexistenceTestCase(TestCase):
    """
    DIET-556: Regression contract for the coexistence bug from migration 0009.

    Migration 0009 created 4 invalid DeviceTypes (ds5000, ds3000, sn5600,
    es1000-48) that must not exist after a correct bootstrap. These tests
    simulate the real pre-0053 path where those stale rows are present
    before load_diet_reference_data is called.

    No pre-purge is performed. Each test creates the 4 stale rows directly,
    then asserts the post-bootstrap contract.

    Expected RED failures and their implementation seams:
    - test_stale_slugs_absent_after_load_without_prepurge
      → migration 0053 not yet written; stale rows survive load
    - test_retire_legacy_removes_all_six_forbidden_slugs
      → RETIRED_SLUGS in retire_legacy_device_types() missing the 4 new slugs
    - test_coexistence_is_idempotent
      → same root as first; double load still does not purge stale rows
    """

    # sn5600 is intentionally absent: neutral slug, not forbidden — must not
    # be purged so future NVIDIA support can add it without a migration.
    FORBIDDEN_SLUGS = ['ds5000', 'ds3000', 'es1000-48']
    REQUIRED_SLUGS = ['celestica-ds5000', 'celestica-es1000']

    def _create_stale_0009_rows(self):
        """
        Reproduce the 4 DeviceTypes + DeviceTypeExtensions that migration 0009
        creates, without any prior delete. Matches as-migrated state for
        environments that ran 0009 before migration 0053 is applied.
        """
        celestica, _ = Manufacturer.objects.get_or_create(
            name='Celestica', defaults={'slug': 'celestica'}
        )
        edgecore, _ = Manufacturer.objects.get_or_create(
            name='Edge-Core', defaults={'slug': 'edge-core'}
        )

        stale_specs = [
            (celestica, 'DS5000',    'ds5000',    False, ['spine', 'server-leaf']),
            (celestica, 'DS3000',    'ds3000',    False, ['server-leaf', 'border-leaf']),
            (edgecore,  'ES1000-48', 'es1000-48', False, ['virtual']),
        ]
        for mfr, model, slug, mclag, roles in stale_specs:
            dt, _ = DeviceType.objects.get_or_create(
                manufacturer=mfr,
                model=model,
                defaults={'slug': slug, 'u_height': 1, 'is_full_depth': False},
            )
            DeviceTypeExtension.objects.get_or_create(
                device_type=dt,
                defaults={'mclag_capable': mclag, 'hedgehog_roles': roles},
            )

    def test_stale_slugs_absent_after_load_without_prepurge(self):
        """
        After creating the 4 stale rows then running load_diet_reference_data
        (no --retire-legacy), all 4 forbidden slugs must be absent.

        RED: fails because load_diet_reference_data does not remove stale rows.
        GREEN: migration 0053 purges them during migrate before this command runs.
        """
        self._create_stale_0009_rows()
        call_command("load_diet_reference_data", stdout=StringIO())
        for slug in self.FORBIDDEN_SLUGS:
            self.assertFalse(
                DeviceType.objects.filter(slug=slug).exists(),
                f"Forbidden legacy slug '{slug}' must be absent after load_diet_reference_data "
                f"(seam: migration 0053 missing)",
            )

    def test_required_slugs_present_after_load_without_prepurge(self):
        """
        After creating stale rows then running load_diet_reference_data,
        the required canonical slugs must be present.

        Expected GREEN in RED state — canonical seeds are slug-keyed and
        independent of the stale rows. Guards against regressions where
        coexistence breaks seed logic.
        """
        self._create_stale_0009_rows()
        call_command("load_diet_reference_data", stdout=StringIO())
        for slug in self.REQUIRED_SLUGS:
            self.assertTrue(
                DeviceType.objects.filter(slug=slug).exists(),
                f"Required canonical slug '{slug}' must exist after load_diet_reference_data",
            )

    def test_canonical_ds5000_correct_after_coexistence(self):
        """
        celestica-ds5000 must have exactly 64 OSFP templates and 0 qsfpdd
        templates even when the stale ds5000 DeviceType was present before load.

        Proves template-type drift does not propagate from the legacy row.
        Expected GREEN in RED state — profile import is slug-keyed.
        """
        self._create_stale_0009_rows()
        call_command("load_diet_reference_data", stdout=StringIO())
        dt = DeviceType.objects.get(slug="celestica-ds5000")
        osfp_count = InterfaceTemplate.objects.filter(
            device_type=dt, type="800gbase-x-osfp"
        ).count()
        qsfpdd_count = InterfaceTemplate.objects.filter(
            device_type=dt, type="800gbase-x-qsfpdd"
        ).count()
        self.assertEqual(
            osfp_count,
            64,
            f"celestica-ds5000 must have 64 OSFP templates after coexistence load; got {osfp_count}",
        )
        self.assertEqual(
            qsfpdd_count,
            0,
            f"celestica-ds5000 must have 0 qsfpdd templates; got {qsfpdd_count}",
        )

    def test_retire_legacy_removes_all_five_forbidden_slugs(self):
        """
        load_diet_reference_data --retire-legacy must remove all 5 forbidden slugs:
        the 3 migration-0009 stale rows (ds5000, ds3000, es1000-48) plus
        celestica-ds5000-leaf/-spine.

        sn5600 is intentionally absent from RETIRED_SLUGS — it is a neutral slug
        that must not be actively purged so future NVIDIA support can add it.

        Note: celestica-ds5000-leaf/-spine are absent by default in a clean test DB;
        the command must not error when they are missing.
        """
        self._create_stale_0009_rows()
        all_five_slugs = self.FORBIDDEN_SLUGS + ['celestica-ds5000-leaf', 'celestica-ds5000-spine']
        call_command("load_diet_reference_data", "--retire-legacy", stdout=StringIO())
        for slug in all_five_slugs:
            self.assertFalse(
                DeviceType.objects.filter(slug=slug).exists(),
                f"Forbidden slug '{slug}' must be absent after --retire-legacy "
                f"(seam: RETIRED_SLUGS missing this slug)",
            )

    def test_coexistence_is_idempotent(self):
        """
        Running load_diet_reference_data twice with stale rows on the first run
        must produce the same final state: forbidden slugs absent, required slugs present.

        RED: fails on the forbidden-absent assertion (same root as
        test_stale_slugs_absent_after_load_without_prepurge — two loads still
        do not purge what migration 0053 should have removed).
        GREEN: idempotency is inherent once migration 0053 removes rows on migrate.
        """
        self._create_stale_0009_rows()
        call_command("load_diet_reference_data", stdout=StringIO())
        call_command("load_diet_reference_data", stdout=StringIO())
        for slug in self.FORBIDDEN_SLUGS:
            self.assertFalse(
                DeviceType.objects.filter(slug=slug).exists(),
                f"Forbidden slug '{slug}' must be absent after double load_diet_reference_data "
                f"(seam: migration 0053 missing)",
            )
        for slug in self.REQUIRED_SLUGS:
            self.assertTrue(
                DeviceType.objects.filter(slug=slug).exists(),
                f"Required canonical slug '{slug}' must exist after double load_diet_reference_data",
            )


class BootstrapInventoryContractTestCase(TestCase):
    """
    DIET-563: Complete bootstrap inventory contract.

    Exact post-seed state that load_diet_reference_data must produce:
      required slugs = 5
      forbidden slugs = 5 (must be absent)
      BreakoutOption count = 16 (14 canonical + 2 from DS5000 profile)
      ModuleType count = 36 (26 transceivers + 10 NICs)
      celestica-ds5000 OSFP interface templates = 64

    Most assertions are green regression guards in RED state.
    The primary RED failures are in test_source_of_truth_docs.py
    (README presence and pointer docstrings).
    """

    def setUp(self):
        # Clear count-sensitive models so --keepdb residue from other tests does
        # not skew assertEqual-count assertions.
        BreakoutOption.objects.all().delete()
        ModuleType.objects.all().delete()

    def _seed(self):
        call_command("load_diet_reference_data", stdout=StringIO())

    def test_required_slugs_all_present(self):
        """All 5 required DeviceType slugs must exist after bootstrap."""
        self._seed()
        required = [
            "celestica-ds5000",
            "celestica-es1000",
            "gpu-server-fe",
            "gpu-server-fe-be",
            "storage-server-200g",
        ]
        for slug in required:
            self.assertTrue(
                DeviceType.objects.filter(slug=slug).exists(),
                f"Required slug '{slug}' missing after load_diet_reference_data",
            )

    def test_forbidden_slugs_all_absent(self):
        """All 5 forbidden DeviceType slugs must be absent after bootstrap."""
        self._seed()
        forbidden = [
            "ds5000",
            "ds3000",
            "es1000-48",
            "celestica-ds5000-leaf",
            "celestica-ds5000-spine",
        ]
        for slug in forbidden:
            self.assertFalse(
                DeviceType.objects.filter(slug=slug).exists(),
                f"Forbidden slug '{slug}' present after load_diet_reference_data",
            )

    def test_breakout_option_count_is_exact(self):
        """
        load_diet_reference_data must produce exactly 23 BreakoutOptions.

        14 canonical ones from load_breakout_options plus 9 added by the full
        hardware profile import (all 18 p_*.go files). The original 16 count
        reflected only the DS5000 profile (14 canonical + 2 from DS5000: 1x50g,
        2x100g). After DIET-569 bundled all 18 hardware profiles the observed
        count is 23 — updated from the verified bootstrap output.
        """
        self._seed()
        count = BreakoutOption.objects.count()
        self.assertEqual(count, 23, f"Expected 23 BreakoutOptions (14 canonical + 9 from full profile import); got {count}")

    def test_module_type_count_is_exact(self):
        """Bootstrap restores exactly the approved 26 optics and 10 NICs."""
        # Pin identities independently of the producer's STATIC_* lists. #784
        # restores the two migration-0048 OSFP optics to repeatable bootstrap;
        # equal totals alone would miss a substituted or misprofiled record.
        expected_transceivers = {
            ("Generic", "OSFP-400G-DR4"),
            ("Generic", "OSFP-200G-DR4"),
            ("Celestica", "R4113-A9220-VR"),
            ("Celestica", "R4113-A9310-SR"),
            ("Celestica", "R4113-A9221-DR"),
            ("Celestica", "R4113-75111-DR"),
            ("Celestica", "R4113-75210-SR"),
            ("Celestica", "R4113-75C41-03"),
            ("Celestica", "R4113-A9311-DR"),
            ("Celestica", "R4113-A9121-FR"),
            ("Celestica", "R4113-98210-BI"),
            ("Celestica", "R4113-98210-SR"),
            ("Celestica", "R4113-98211-DR"),
            ("Celestica", "R4113-98111-ZB"),
            ("Celestica", "R4113-98111-ZR"),
            ("Generic", "QSFP112-200GBASE-SR2"),
            ("EPS Global", "T1-QSFP112-200G-SR2"),
            ("EPS Global", "T1-OSFP112-400G-SR4"),
            ("EPS Global", "T1-QSFP28-100G-SR4"),
            ("Generic", "SFP28-25GBASE-SR"),
            ("Celestica", "Celestica-SFP28-25GBASE-SR-PLACEHOLDER"),
            ("Generic", "SFP+-10GBASE-SR"),
            ("Celestica", "Celestica-SFP+-10GBASE-SR-PLACEHOLDER"),
            ("Generic", "SFP+-10GBASE-T"),
            ("Generic", "RJ45-1000BASE-T"),
            ("Celestica", "Built-in-RJ45"),
        }
        expected_nics = {
            ("Broadcom", "BCM957508-P2100G"),
            ("Supermicro", "AOC-CX766003N-SQ0"),
            ("Supermicro", "GPU-NVDPU-BA3220-C"),
            ("Supermicro", "AOC-CX7AH0078-DTZ"),
            ("Supermicro", "AOC-AG-I4M-O"),
            ("Supermicro", "AOC-AG-I2M-O"),
            ("Supermicro", "AOC-CX7AH0079-DTZ"),
            ("Supermicro", "AOC-ATG-i2TM-O"),
            ("Supermicro", "AOC-S25G6-M2S-O"),
            ("Supermicro", "AOC-A100G-B2CM-O"),
        }
        self._seed()
        count = ModuleType.objects.count()
        self.assertEqual(
            count,
            36,
            f"Expected exactly 36 ModuleTypes (26 transceivers + 10 NICs); got {count}",
        )
        self.assertSetEqual(
            set(ModuleType.objects.filter(profile__name="Network Transceiver")
                .values_list("manufacturer__name", "model")),
            expected_transceivers,
        )
        self.assertSetEqual(
            set(ModuleType.objects.filter(profile__isnull=True)
                .values_list("manufacturer__name", "model")),
            expected_nics,
        )

    def test_ds5000_osfp_interface_template_count(self):
        """celestica-ds5000 must have exactly 64 OSFP interface templates."""
        self._seed()
        dt = DeviceType.objects.get(slug="celestica-ds5000")
        count = InterfaceTemplate.objects.filter(
            device_type=dt, type="800gbase-x-osfp"
        ).count()
        self.assertEqual(count, 64, f"Expected 64 OSFP templates on celestica-ds5000; got {count}")


class BundledProfileCompletenessTestCase(TestCase):
    """
    DIET-569: All 18 hardware Go profile files must exist in fabric_profiles/.

    Tests in this class do NOT call load_diet_reference_data — they verify the
    presence of the source files on disk, independently of the import path.

    RED: 17 of 18 expected files are missing.  Only p_bcm_celestica_ds5000.go
    is currently bundled.
    GREEN: all 17 missing files are copied from fabric v0.98.0.

    Implementation seam: missing .go files in fabric_profiles/.
    """

    _PROFILE_DIR = Path(__file__).resolve().parents[2] / "fabric_profiles"

    def test_all_expected_profile_files_present(self):
        """
        Every filename in EXPECTED_BUNDLED_PROFILE_FILES must exist on disk.

        RED: 17 files are absent; the sorted missing list names the gap explicitly.
        GREEN: all 18 files are present after the file copy.
        """
        missing = sorted(
            fname for fname in EXPECTED_BUNDLED_PROFILE_FILES
            if not (self._PROFILE_DIR / fname).is_file()
        )
        self.assertEqual(
            missing,
            [],
            f"Missing bundled profile file(s) in fabric_profiles/ "
            f"(seam: copy 17 files from fabric v0.98.0): {missing}",
        )

    def test_bundled_profile_file_count(self):
        """
        fabric_profiles/ must contain exactly 18 p_*.go files.

        RED: only 1 file is present (p_bcm_celestica_ds5000.go).
        GREEN: 18 files present after the file copy.
        """
        actual = sorted(f.name for f in self._PROFILE_DIR.glob("p_*.go"))
        self.assertEqual(
            len(actual),
            18,
            f"Expected 18 p_*.go files in fabric_profiles/; "
            f"found {len(actual)}: {actual}",
        )


class FullSwitchCatalogBootstrapTestCase(TestCase):
    """
    DIET-569: load_diet_reference_data must seed all 21 required switch DeviceTypes.

    RED failures in this class are attributable to two implementation seams:
      (1) 17 bundled profile files are missing from fabric_profiles/
      (2) import_bundled_switch_profiles() passes profiles="celestica-ds5000" to
          import_fabric_profiles, filtering out everything except DS5000

    Both seams must be fixed in GREEN before these tests pass.

    Currently 2 of 21 required slugs are produced by bootstrap:
      celestica-ds5000  (profile import passes the DS5000-only filter)
      celestica-es1000  (seed_management_switch_device_types — independent path)
    The DS5000-only filter also blocks vs and vs-clsp (the VIRTUAL_SWITCH_PROFILES
    loop in import_fabric_profiles respects the profiles= filter too).
    The remaining 19 slugs are absent until both seams are resolved.

    Extras tolerated: assertions use filter(slug__in=REQUIRED_SWITCH_SLUGS) so
    operator-added DeviceTypes do not cause false failures.
    """

    def _seed(self):
        call_command("load_diet_reference_data", stdout=StringIO())

    def test_all_required_switch_slugs_present_after_bootstrap(self):
        """
        Every slug in REQUIRED_SWITCH_SLUGS must exist after load_diet_reference_data.

        RED: 17 slugs are missing (all BCM+CLSP hardware except DS5000).
        GREEN: all 21 slugs present after file copy + filter removal.
        """
        self._seed()
        missing = sorted(
            slug for slug in REQUIRED_SWITCH_SLUGS
            if not DeviceType.objects.filter(slug=slug).exists()
        )
        self.assertEqual(
            missing,
            [],
            f"Missing switch slugs after load_diet_reference_data "
            f"(seam: missing files + DS5000-only filter): {missing}",
        )

    def test_required_switch_slug_count_is_exact(self):
        """
        Exactly 21 of the required switch slugs must be present after bootstrap.

        Uses filter(slug__in=REQUIRED_SWITCH_SLUGS) so operator-added extras are
        not counted.

        RED: exactly 2 of 21 slugs are present (celestica-ds5000, celestica-es1000).
        GREEN: all 21 present.
        """
        self._seed()
        present = DeviceType.objects.filter(slug__in=REQUIRED_SWITCH_SLUGS).count()
        missing = sorted(
            slug for slug in REQUIRED_SWITCH_SLUGS
            if not DeviceType.objects.filter(slug=slug).exists()
        )
        self.assertEqual(
            present,
            21,
            f"Expected 21 required switch slugs; found {present}. "
            f"Missing (seam: missing files + DS5000-only filter): {missing}",
        )


class OSFPBootstrapRecoveryTestCase(TestCase):
    """#781: bootstrap must restore #434 optics without replaying migrations."""

    MODELS = ('OSFP-400G-DR4', 'OSFP-200G-DR4')

    def _seed(self):
        call_command('load_diet_reference_data', stdout=StringIO(), stderr=StringIO())

    def _assert_optics(self):
        ids = {}
        for model, speed in zip(self.MODELS, (400, 200)):
            with self.subTest(model=model):
                optic = ModuleType.objects.get(manufacturer__name='Generic', model=model)
                self.assertIsNotNone(optic.profile)
                self.assertEqual(optic.profile.name, 'Network Transceiver')
                # Explicit #434 / migration0048 expectations, independent of seed_catalog.
                self.assertEqual(optic.attribute_data, {
                    'cage_type': 'OSFP', 'medium': 'SMF', 'connector': 'MPO-12',
                    'wavelength_nm': 1310, 'standard': f'{speed}GBASE-DR4',
                    'reach_class': 'DR', 'lane_count': 4,
                    'host_serdes_gbps_per_lane': speed // 4,
                    'optical_lane_pattern': 'DR4', 'gearbox_present': False,
                    'cable_assembly_type': 'none', 'breakout_topology': '1x',
                })
                self.assertFalse(optic.interfacetemplates.exists())
                ids[model] = optic.pk
        self.assertEqual(len(ids), 2)
        return ids

    def test_bootstrap_restores_missing_optics_and_is_idempotent(self):
        # Transactional test DB only: simulate these two records being absent.
        ModuleType.objects.filter(
            manufacturer__name='Generic', model__in=self.MODELS,
        ).delete()
        self._seed()
        first_ids = self._assert_optics()
        self._seed()
        self.assertEqual(self._assert_optics(), first_ids)

    def test_bootstrap_repairs_placeholders_before_real_xoc_case_ingestion(self):
        generic, _ = Manufacturer.objects.get_or_create(
            name='Generic', defaults={'slug': 'generic'},
        )
        ids = {}
        for model in self.MODELS:
            optic, _ = ModuleType.objects.update_or_create(
                manufacturer=generic, model=model,
                defaults={'profile': None, 'attribute_data': {}},
            )
            # Migration0049's invariant: optics must not add host interfaces.
            InterfaceTemplate.objects.get_or_create(
                module_type=optic, name='legacy-port0', defaults={'type': 'other'},
            )
            ids[model] = optic.pk
        self._seed()
        self.assertEqual(self._assert_optics(), ids)

        call_command(
            'apply_diet_test_case', '--case', 'training_xoc64_1xopg64_mesh_conv_sh',
            stdout=StringIO(), stderr=StringIO(),
        )
        from netbox_hedgehog.models.topology_planning import PlanServerConnection, TopologyPlan
        plan = TopologyPlan.objects.get(
            custom_field_data__yaml_case_id='training_xoc64_1xopg64_mesh_conv_sh',
        )
        scale_out = PlanServerConnection.objects.get(
            server_class__plan=plan, server_class__server_class_id='compute_xpu',
            connection_id='scale-out',
        )
        self.assertEqual(scale_out.transceiver_module_type_id, ids['OSFP-400G-DR4'])
        soc_storage = PlanServerConnection.objects.get(
            server_class__plan=plan, server_class__server_class_id='compute_xpu',
            connection_id='soc-storage',
        )
        # Preserve current case intent; the older #434 shorthand is not its current mapping.
        self.assertEqual(soc_storage.transceiver_module_type.model, 'QSFP112-200GBASE-SR2')
