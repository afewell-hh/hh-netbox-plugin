"""
RED tests for YAML case ingestion engine (DIET-TEST Phase 3).

These tests define expected behavior for:
- upsert from validated YAML payload
- idempotent apply
- ownership conflict protection
- prune behavior
- require-reference strict mode
"""

from __future__ import annotations

import importlib

from django.test import TestCase

from netbox_hedgehog.models.topology_planning import PlanSwitchClass, TopologyPlan


class YAMLCaseIngestionRedTestCase(TestCase):
    """RED: ingestion contract tests."""

    def _import_ingest(self):
        try:
            return importlib.import_module("netbox_hedgehog.test_cases.ingest")
        except ModuleNotFoundError as exc:
            self.fail(
                "Missing module netbox_hedgehog.test_cases.ingest. "
                "Phase 4 must implement YAML ingestion engine. "
                f"Original error: {exc}"
            )

    def _minimal_case(self, case_id="case_min"):
        return {
            "meta": {
                "case_id": case_id,
                "name": f"Case {case_id}",
                "version": 1,
                "managed_by": "yaml",
            },
            "plan": {
                "name": f"Plan {case_id}",
                "status": "draft",
                "description": "yaml-managed test plan",
            },
            "switch_classes": [],
            "server_classes": [],
            "server_connections": [],
        }

    def test_apply_case_upserts_plan_graph(self):
        ingest = self._import_ingest()
        case = self._minimal_case("upsert_case")

        ingest.apply_case(case, clean=False, prune=False, reference_mode="ensure")

        self.assertTrue(TopologyPlan.objects.filter(name="Plan upsert_case").exists())

    def test_omitted_profile_keeps_existing_switch_identity(self):
        from netbox_hedgehog.models.topology_planning import DeviceTypeExtension

        ingest = self._import_ingest()
        case = self._minimal_case("switch_profile")
        extension = {"id": "leaf", "device_type": "switch", "hedgehog_profile_name": "site-profile"}
        case["reference_data"] = {
            "manufacturers": [{"id": "vendor", "name": "Profile Vendor", "slug": "profile-vendor"}],
            "device_types": [{"id": "switch", "manufacturer": "vendor", "model": "Local Leaf"}],
            "device_type_extensions": [extension],
        }
        ingest.apply_case(case)
        ext = DeviceTypeExtension.objects.get(device_type__model="Local Leaf")
        self.assertEqual(ext.hedgehog_profile_name, "site-profile")
        del extension["hedgehog_profile_name"]
        ingest.apply_case(case)
        ext.refresh_from_db()
        self.assertEqual(ext.hedgehog_profile_name, "site-profile")

    def test_apply_case_is_idempotent(self):
        ingest = self._import_ingest()
        case = self._minimal_case("idempotent_case")

        ingest.apply_case(case, clean=False, prune=False, reference_mode="ensure")
        ingest.apply_case(case, clean=False, prune=False, reference_mode="ensure")

        self.assertEqual(TopologyPlan.objects.filter(name="Plan idempotent_case").count(), 1)

    def test_apply_case_rejects_ownership_conflict(self):
        ingest = self._import_ingest()
        TopologyPlan.objects.create(name="Plan conflict_case", status="draft")
        case = self._minimal_case("conflict_case")

        with self.assertRaises(Exception):
            ingest.apply_case(case, clean=False, prune=False, reference_mode="ensure")

    def test_apply_case_prune_deletes_removed_objects(self):
        ingest = self._import_ingest()
        case = self._minimal_case("prune_case")

        ingest.apply_case(case, clean=False, prune=False, reference_mode="ensure")
        self.assertTrue(TopologyPlan.objects.filter(name="Plan prune_case").exists())

        case["plan"]["name"] = "Plan prune_case_renamed"
        ingest.apply_case(case, clean=False, prune=True, reference_mode="ensure")

        self.assertFalse(TopologyPlan.objects.filter(name="Plan prune_case").exists())
        self.assertTrue(TopologyPlan.objects.filter(name="Plan prune_case_renamed").exists())

    def test_apply_case_require_reference_mode_fails_missing_reference(self):
        ingest = self._import_ingest()
        case = self._minimal_case("require_ref_case")
        case["reference_data"] = {
            "manufacturers": [{"name": "Missing Vendor", "slug": "missing-vendor"}],
        }

        with self.assertRaises(Exception):
            ingest.apply_case(case, clean=False, prune=False, reference_mode="require")

    def _port_case(self, case_id, ports, slug="osfp-sw-829", model="OSFP SW 829"):
        case = self._minimal_case(case_id)
        case["reference_data"] = {
            "manufacturers": [{"id": "mfr", "name": "Mfr 829", "slug": "mfr-829"}],
            "device_types": [
                {
                    "id": "sw",
                    "manufacturer": "mfr",
                    "model": model,
                    "slug": slug,
                    "interface_templates": [{"name": n, "type": t} for n, t in ports],
                }
            ],
        }
        return case

    def _types(self, model):
        from dcim.models import InterfaceTemplate

        return dict(
            InterfaceTemplate.objects.filter(device_type__model=model).values_list("name", "type")
        )

    def test_829_fresh_osfp_templates_keep_declared_type(self):
        ingest = self._import_ingest()
        ports = [("E1/1", "800gbase-x-osfp"), ("E1/2", "800gbase-x-osfp")]
        ingest.apply_case(self._port_case("c829_fresh", ports))
        self.assertEqual(self._types("OSFP SW 829"), dict(ports))

    def test_829_one_conflicting_parent_is_rejected_with_counts_matching(self):
        """One QSFP-DD parent among OSFP ports: counts match, identity must not."""
        from dcim.models import DeviceType, InterfaceTemplate, Manufacturer

        ingest = self._import_ingest()
        mfr = Manufacturer.objects.create(name="Mfr 829", slug="mfr-829")
        dt = DeviceType.objects.create(manufacturer=mfr, model="OSFP SW 829", slug="osfp-sw-829")
        InterfaceTemplate.objects.create(device_type=dt, name="E1/1", type="800gbase-x-osfp")
        InterfaceTemplate.objects.create(device_type=dt, name="E1/2", type="800gbase-x-qsfpdd")
        ports = [("E1/1", "800gbase-x-osfp"), ("E1/2", "800gbase-x-osfp")]

        with self.assertRaises(ingest.TestCaseValidationError) as ctx:
            ingest.apply_case(self._port_case("c829_conflict", ports))

        errors = ctx.exception.errors if hasattr(ctx.exception, "errors") else [str(ctx.exception)]
        text = str(errors)
        self.assertIn("interface_template_type_conflict", text)
        self.assertIn("E1/2", text)
        self.assertNotIn("E1/1]", text)  # matching OSFP parent is not flagged
        # Existing operator data is not retyped.
        self.assertEqual(self._types("OSFP SW 829")["E1/2"], "800gbase-x-qsfpdd")
        self.assertEqual(self._types("OSFP SW 829")["E1/1"], "800gbase-x-osfp")

    def test_829_matching_preexisting_osfp_and_valid_qsfpdd_control_accepted(self):
        from dcim.models import DeviceType, InterfaceTemplate, Manufacturer

        ingest = self._import_ingest()
        mfr = Manufacturer.objects.create(name="Mfr 829", slug="mfr-829")
        dt = DeviceType.objects.create(manufacturer=mfr, model="Mixed SW 829", slug="mixed-sw-829")
        InterfaceTemplate.objects.create(device_type=dt, name="E1/1", type="800gbase-x-osfp")
        InterfaceTemplate.objects.create(device_type=dt, name="E1/2", type="800gbase-x-qsfpdd")
        ports = [("E1/1", "800gbase-x-osfp"), ("E1/2", "800gbase-x-qsfpdd")]

        ingest.apply_case(self._port_case("c829_ok", ports, slug="mixed-sw-829", model="Mixed SW 829"))

        self.assertEqual(self._types("Mixed SW 829"), dict(ports))

    def test_apply_case_persists_explicit_mesh_topology(self):
        ingest = self._import_ingest()
        case = self._minimal_case("mesh_case")
        case["reference_data"] = {
            "manufacturers": [
                {"id": "mesh_mfr", "name": "Mesh Mfr", "slug": "mesh-mfr"},
            ],
            "device_types": [
                {
                    "id": "mesh_switch_dt",
                    "manufacturer": "mesh_mfr",
                    "model": "Mesh Switch",
                    "slug": "mesh-switch",
                    "interface_templates": [
                        {"name": "E1/1", "type": "100gbase-x-qsfp28"},
                    ],
                },
            ],
            "device_type_extensions": [
                {
                    "id": "mesh_switch_ext",
                    "device_type": "mesh_switch_dt",
                    "hedgehog_roles": ["server-leaf"],
                    "native_speed": 100,
                    "uplink_ports": 0,
                    "supported_breakouts": ["1x100g"],
                },
            ],
        }
        case["switch_classes"] = [
            {
                "switch_class_id": "mesh-leaf",
                "fabric_name": "frontend",
                "fabric_class": "managed",
                "hedgehog_role": "server-leaf",
                "device_type_extension": "mesh_switch_ext",
                "topology_mode": "mesh",
                "override_quantity": 2,
            },
        ]

        plan = ingest.apply_case(case, clean=False, prune=False, reference_mode="ensure")

        plan.refresh_from_db()
        switch_class = PlanSwitchClass.objects.get(plan=plan, switch_class_id="mesh-leaf")
        self.assertEqual(switch_class.topology_mode, "mesh")
