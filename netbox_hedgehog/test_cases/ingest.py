"""Ingestion engine for validated YAML case payloads."""

from __future__ import annotations

from django.db import IntegrityError, transaction
from dcim.models import DeviceType, InterfaceTemplate, Manufacturer, ModuleType

from netbox_hedgehog.models.topology_planning import (
    BreakoutOption,
    DeviceTypeExtension,
    GenerationState,
    PlanServerClass,
    PlanServerNIC,
    PlanServerConnection,
    PlanSwitchClass,
    SwitchPortZone,
    TopologyPlan,
)
from netbox_hedgehog.services._fabric_utils import _legacy_fabric_name_to_class

from .assertions import planning_counts
from .exceptions import TestCaseValidationError
from .schema import validate_case_dict


def _typed_json_equal(a, b) -> bool:
    """Exact typed JSON equality: bool is not int (True != 1), 1 != 1.0, list order kept."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_typed_json_equal(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_typed_json_equal(x, y) for x, y in zip(a, b))
    return a == b


def _layout_key_paths(value, path: str) -> list[str]:
    """Every path in a raw payload carrying the hnp_nic_cage_map key."""
    from netbox_hedgehog.services.nic_cage_layout import LAYOUT_KEY

    found = []
    if isinstance(value, dict):
        for key, child in value.items():
            child_path = f"{path}.{key}" if path else str(key)
            if key == LAYOUT_KEY:
                found.append(child_path)
            found.extend(_layout_key_paths(child, child_path))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            found.extend(_layout_key_paths(child, f"{path}[{index}]"))
    return found


def _authoring_error(path: str) -> dict:
    return {
        "severity": "error",
        "code": "nic_layout_authoring_forbidden",
        "path": path,
        "message": (
            "hnp_nic_cage_map cannot be authored through YAML case ingest. Configure it on the "
            "NIC ModuleType via the native NetBox ModuleType/Profile API and verify the persisted "
            "GET round-trip; reference the configured type here."
        ),
    }


def _guard_raw_nic_layout_authoring(raw_case) -> dict:
    """CAGE37 C02/C03 guard on the RAW payload (before schema normalization).

    V2: any hnp_nic_cage_map anywhere (NIC/module_type/test_fixtures) is rejected.
    V1: allowed only as reference_data.module_types[*].attribute_data, where it is
    later checked against the existing catalog row (exact whole-payload equality);
    everywhere else it is rejected. Returns {rid: (present, raw attribute_data)}.
    """
    import copy

    if not isinstance(raw_case, dict):
        return {}
    paths = _layout_key_paths(raw_case, "")
    raw_attrs: dict = {}
    if raw_case.get("apiVersion") == "diet/v2":
        if paths:
            raise TestCaseValidationError([_authoring_error(p) for p in paths])
        return raw_attrs
    module_types = (raw_case.get("reference_data") or {}).get("module_types") or []
    allowed = set()
    duplicates = []
    if isinstance(module_types, list):
        for index, item in enumerate(module_types):
            if not isinstance(item, dict):
                continue
            prefix = f"reference_data.module_types[{index}].attribute_data"
            allowed.update(p for p in paths if p.startswith(prefix + ".") and p.count(".") == prefix.count(".") + 1)
            rid = item.get("id")
            if rid:
                if rid in raw_attrs:
                    # Raw evidence is keyed per reference ID; a later declaration must never
                    # overwrite an earlier one's evidence, so duplicates are rejected before
                    # any effect (CAGE39 review01 P2-1).
                    duplicates.append({
                        "severity": "error",
                        "code": "duplicate_reference_id",
                        "path": f"reference_data.module_types[{index}].id",
                        "message": f"Duplicate module type reference id {rid!r}; ids must be unique.",
                    })
                    continue
                raw_attrs[rid] = ("attribute_data" in item, copy.deepcopy(item.get("attribute_data")))
    if duplicates:
        raise TestCaseValidationError(duplicates)
    forbidden = [p for p in paths if p not in allowed]
    if forbidden:
        raise TestCaseValidationError([_authoring_error(p) for p in forbidden])
    return raw_attrs


def _mapped_reference_errors(obj, item: dict, raw: tuple | None, rid) -> list[dict]:
    """Read-only checks for an EXISTING mapped catalog ModuleType (both modes)."""
    path = f"reference_data.module_types[{rid}]"
    errors = []
    present, supplied = raw if raw is not None else ("attribute_data" in item, item.get("attribute_data"))
    if present and not _typed_json_equal(supplied, obj.attribute_data):
        errors.append({
            "severity": "error",
            "code": "mapped_catalog_reference_conflict",
            "path": f"{path}.attribute_data",
            "message": (
                f"ModuleType '{obj.model}' carries hnp_nic_cage_map; it is a read-only catalog "
                "reference. Omit attribute_data or supply the ENTIRE existing payload exactly."
            ),
        })
    declared = item.get("interface_templates")
    if declared is None:
        # Absent (or explicit empty YAML value): nothing declared, nothing to match.
        declared = []
    if not isinstance(declared, list):
        # The V1 schema validator does not check this shape; reject it here, before
        # any iteration, instead of iterating a string/dict/scalar container.
        errors.append({
            "severity": "error",
            "code": "mapped_catalog_reference_conflict",
            "path": f"{path}.interface_templates",
            "message": (
                f"interface_templates for mapped ModuleType '{obj.model}' must be a list of "
                f"{{name, type}} mappings (got {type(declared).__name__})."
            ),
        })
        return errors
    existing = {(t.name, t.type) for t in InterfaceTemplate.objects.filter(module_type=obj)}
    for index, iface in enumerate(declared):
        # Shape first: item must be a mapping with nonempty STRING name and type, so
        # no .get() on a non-dict and no set membership with unhashable values.
        if not isinstance(iface, dict):
            errors.append({
                "severity": "error",
                "code": "mapped_catalog_reference_conflict",
                "path": f"{path}.interface_templates[{index}]",
                "message": (
                    f"Interface template declaration {iface!r} for mapped ModuleType '{obj.model}' "
                    f"must be a mapping with string name and type (got {type(iface).__name__})."
                ),
            })
            continue
        name, iface_type = iface.get("name"), iface.get("type")
        bad_fields = [
            field for field, value in (("name", name), ("type", iface_type))
            if not isinstance(value, str) or not value
        ]
        if bad_fields:
            errors.append({
                "severity": "error",
                "code": "mapped_catalog_reference_conflict",
                "path": f"{path}.interface_templates[{index}]",
                "message": (
                    f"Interface template declaration on mapped ModuleType '{obj.model}' requires "
                    f"nonempty string {' and '.join(bad_fields)} (got name={name!r}, type={iface_type!r}); "
                    "a name-only declaration never silently defaults/assumes the type."
                ),
            })
            continue
        # C02: mapped templates must resolve to an existing EXACT (name, type) row.
        if (name, iface_type) not in existing:
            errors.append({
                "severity": "error",
                "code": "mapped_catalog_reference_conflict",
                "path": f"{path}.interface_templates[{name}]",
                "message": (
                    f"Interface template {name!r} does not match an existing exact template on mapped "
                    f"ModuleType '{obj.model}'; templates of mapped types are never added or updated."
                ),
            })
    return errors


def _owned_case_filter(case_id: str):
    return TopologyPlan.objects.filter(
        custom_field_data__managed_by="yaml",
        custom_field_data__yaml_case_id=case_id,
    )


def _validate_reference_data(case: dict, reference_mode: str) -> None:
    if reference_mode != "require":
        return
    reference_data = case.get("reference_data", {})
    manufacturers = reference_data.get("manufacturers", [])
    errors = []
    for index, manufacturer in enumerate(manufacturers):
        name = manufacturer.get("name")
        slug = manufacturer.get("slug")
        exists = False
        if name:
            exists = Manufacturer.objects.filter(name=name).exists()
        elif slug:
            exists = Manufacturer.objects.filter(slug=slug).exists()
        if not exists:
            errors.append(
                {
                    "severity": "error",
                    "code": "missing_reference",
                    "path": f"reference_data.manufacturers[{index}]",
                    "message": f"Missing manufacturer: name={name!r} slug={slug!r}",
                    "hint": "Use ensure mode or pre-create reference data.",
                }
            )
    if errors:
        raise TestCaseValidationError(errors)


def _ensure_reference_data(case: dict, reference_mode: str, raw_module_type_attrs: dict | None = None) -> dict:
    """
    Ensure or resolve reference data.

    Returns dict of reference maps keyed by case-local IDs.

    ``raw_module_type_attrs`` (rid -> (present, raw attribute_data)) carries the
    pre-normalization payload so mapped-type equality is exact and typed.
    """
    from netbox_hedgehog.services.nic_cage_layout import LAYOUT_KEY as NIC_LAYOUT_KEY
    from netbox_hedgehog.services.nic_cage_layout import has_layout as has_nic_layout

    reference_data = case.get("reference_data", {})
    refs = {
        "manufacturers": {},
        "device_types": {},
        "device_type_extensions": {},
        "breakout_options": {},
        "module_types": {},
    }
    errors: list[dict] = []

    # Manufacturers
    for item in reference_data.get("manufacturers", []):
        rid = item.get("id")
        name = item.get("name")
        slug = item.get("slug")
        if not rid or not name:
            errors.append(
                {
                    "severity": "error",
                    "code": "missing_required",
                    "path": "reference_data.manufacturers",
                    "message": "Manufacturer requires id and name",
                }
            )
            continue
        obj = Manufacturer.objects.filter(name=name).first()
        if not obj and slug:
            obj = Manufacturer.objects.filter(slug=slug).first()
        if reference_mode == "require":
            if not obj:
                errors.append(
                    {
                        "severity": "error",
                        "code": "missing_reference",
                        "path": f"reference_data.manufacturers[{rid}]",
                        "message": f"Missing manufacturer '{name}'",
                    }
                )
                continue
        else:
            obj, _ = Manufacturer.objects.get_or_create(name=name, defaults={"slug": slug or rid})
        refs["manufacturers"][rid] = obj

    # Device types
    for item in reference_data.get("device_types", []):
        rid = item.get("id")
        manufacturer_ref = item.get("manufacturer")
        model = item.get("model")
        slug = item.get("slug")
        if not rid or not manufacturer_ref or not model:
            errors.append(
                {
                    "severity": "error",
                    "code": "missing_required",
                    "path": f"reference_data.device_types[{rid or 'unknown'}]",
                    "message": "DeviceType requires id, manufacturer, and model",
                }
            )
            continue
        manufacturer = refs["manufacturers"].get(manufacturer_ref)
        if not manufacturer:
            errors.append(
                {
                    "severity": "error",
                    "code": "unknown_reference",
                    "path": f"reference_data.device_types[{rid}].manufacturer",
                    "message": f"Unknown manufacturer ref '{manufacturer_ref}'",
                }
            )
            continue

        obj = DeviceType.objects.filter(manufacturer=manufacturer, model=model).first()
        if not obj and slug:
            # Dirty local DBs may already have the canonical DeviceType under the
            # same slug but a different model string (for example DS2000/DS1000
            # rows seeded by load_diet_reference_data). Reuse that row instead of
            # attempting a duplicate create that collides on the unique slug.
            obj = DeviceType.objects.filter(manufacturer=manufacturer, slug=slug).first()
        if reference_mode == "require":
            if not obj:
                errors.append(
                    {
                        "severity": "error",
                        "code": "missing_reference",
                        "path": f"reference_data.device_types[{rid}]",
                        "message": f"Missing DeviceType '{model}'",
                    }
                )
                continue
        else:
            try:
                obj, _ = DeviceType.objects.get_or_create(
                    manufacturer=manufacturer,
                    model=model,
                    defaults={
                        "slug": slug or model.lower().replace(" ", "-"),
                        "u_height": item.get("u_height", 1),
                        "is_full_depth": item.get("is_full_depth", False),
                    },
                )
            except IntegrityError:
                if not slug:
                    raise
                obj = DeviceType.objects.filter(
                    manufacturer=manufacturer,
                    slug=slug,
                ).first()
                if obj is None:
                    raise
        for iface in item.get("interface_templates", []):
            tpl, _ = InterfaceTemplate.objects.get_or_create(
                device_type=obj,
                name=iface["name"],
                defaults={"type": iface.get("type", "other")},
            )
            declared_type = iface.get("type")
            # #829: get_or_create keeps a same-name template as-is, so a
            # pre-existing template (e.g. migration 0009's SN5600 seed with
            # 800gbase-x-qsfpdd) silently overrode the declared type. Surface the
            # conflict instead of retyping or ignoring it. Only an explicitly
            # declared type is compared; name-only entries keep prior behavior.
            if declared_type and tpl.type != declared_type:
                errors.append(
                    {
                        "severity": "error",
                        "code": "interface_template_type_conflict",
                        "path": f"reference_data.device_types[{rid}].interface_templates[{iface['name']}]",
                        "message": (
                            f"DeviceType '{obj.model}' already has interface template "
                            f"'{iface['name']}' with type '{tpl.type}', but the case declares "
                            f"'{declared_type}'. Existing templates are not retyped; "
                            "reconcile the template or the case."
                        ),
                    }
                )
        refs["device_types"][rid] = obj

    # DeviceTypeExtensions
    for item in reference_data.get("device_type_extensions", []):
        rid = item.get("id")
        device_type_ref = item.get("device_type")
        if not rid or not device_type_ref:
            errors.append(
                {
                    "severity": "error",
                    "code": "missing_required",
                    "path": "reference_data.device_type_extensions",
                    "message": "DeviceTypeExtension requires id and device_type",
                }
            )
            continue
        device_type = refs["device_types"].get(device_type_ref)
        if not device_type:
            errors.append(
                {
                    "severity": "error",
                    "code": "unknown_reference",
                    "path": f"reference_data.device_type_extensions[{rid}].device_type",
                    "message": f"Unknown device_type ref '{device_type_ref}'",
                }
            )
            continue
        defaults = {
            "mclag_capable": item.get("mclag_capable", False),
            "hedgehog_roles": item.get("hedgehog_roles", []),
            "supported_breakouts": item.get("supported_breakouts", []),
            "native_speed": item.get("native_speed"),
            "uplink_ports": item.get("uplink_ports"),
            "notes": item.get("notes", ""),
        }
        if reference_mode == "require":
            obj = DeviceTypeExtension.objects.filter(device_type=device_type).first()
            if not obj:
                errors.append(
                    {
                        "severity": "error",
                        "code": "missing_reference",
                        "path": f"reference_data.device_type_extensions[{rid}]",
                        "message": f"Missing DeviceTypeExtension for '{device_type}'",
                    }
                )
                continue
        else:
            # An omitted optional field must not erase an imported switch profile.
            if "hedgehog_profile_name" in item:
                defaults["hedgehog_profile_name"] = item["hedgehog_profile_name"]
            obj, _ = DeviceTypeExtension.objects.update_or_create(device_type=device_type, defaults=defaults)
        refs["device_type_extensions"][rid] = obj

    # Breakout options
    for item in reference_data.get("breakout_options", []):
        rid = item.get("id")
        breakout_id = item.get("breakout_id")
        if not rid or not breakout_id:
            errors.append(
                {
                    "severity": "error",
                    "code": "missing_required",
                    "path": "reference_data.breakout_options",
                    "message": "BreakoutOption requires id and breakout_id",
                }
            )
            continue
        defaults = {
            "from_speed": item.get("from_speed", 0),
            "logical_ports": item.get("logical_ports", 1),
            "logical_speed": item.get("logical_speed", 0),
        }
        if reference_mode == "require":
            obj = BreakoutOption.objects.filter(breakout_id=breakout_id).first()
            if not obj:
                errors.append(
                    {
                        "severity": "error",
                        "code": "missing_reference",
                        "path": f"reference_data.breakout_options[{rid}]",
                        "message": f"Missing BreakoutOption '{breakout_id}'",
                    }
                )
                continue
        else:
            obj, _ = BreakoutOption.objects.update_or_create(breakout_id=breakout_id, defaults=defaults)
        refs["breakout_options"][rid] = obj

    # Module types
    for item in reference_data.get("module_types", []):
        rid = item.get("id")
        manufacturer_ref = item.get("manufacturer")
        model = item.get("model")
        if not rid or not manufacturer_ref or not model:
            errors.append(
                {
                    "severity": "error",
                    "code": "missing_required",
                    "path": "reference_data.module_types",
                    "message": "ModuleType requires id, manufacturer, model",
                }
            )
            continue
        manufacturer = refs["manufacturers"].get(manufacturer_ref)
        if not manufacturer:
            errors.append(
                {
                    "severity": "error",
                    "code": "unknown_reference",
                    "path": f"reference_data.module_types[{rid}].manufacturer",
                    "message": f"Unknown manufacturer ref '{manufacturer_ref}'",
                }
            )
            continue
        obj = ModuleType.objects.filter(manufacturer=manufacturer, model=model).first()
        # CAGE37 C02: existing mapped types are read-only catalog references in
        # BOTH modes: no attribute/profile/template writes, whole-payload equality.
        if obj is not None and has_nic_layout(obj):
            mapped_errors = _mapped_reference_errors(obj, item, (raw_module_type_attrs or {}).get(rid), rid)
            if mapped_errors:
                errors.extend(mapped_errors)
                continue
            refs["module_types"][rid] = obj
            continue
        raw_present, raw_supplied = (raw_module_type_attrs or {}).get(
            rid, ("attribute_data" in item, item.get("attribute_data")))
        if raw_present and isinstance(raw_supplied, dict) and NIC_LAYOUT_KEY in raw_supplied:
            errors.append(_authoring_error(f"reference_data.module_types[{rid}].attribute_data"))
            continue
        if reference_mode == "require":
            if not obj:
                errors.append(
                    {
                        "severity": "error",
                        "code": "missing_reference",
                        "path": f"reference_data.module_types[{rid}]",
                        "message": f"Missing ModuleType '{model}'",
                    }
                )
                continue
        else:
            obj, _ = ModuleType.objects.get_or_create(
                manufacturer=manufacturer,
                model=model,
                defaults={"attribute_data": item.get("attribute_data", {})},
            )
            if item.get("attribute_data"):
                obj.attribute_data = item["attribute_data"]
                obj.save(update_fields=["attribute_data"])
        for iface in item.get("interface_templates", []):
            InterfaceTemplate.objects.get_or_create(
                module_type=obj,
                name=iface["name"],
                defaults={"type": iface.get("type", "other")},
            )
        refs["module_types"][rid] = obj

    if errors:
        raise TestCaseValidationError(errors)
    return refs


def _run_expected_assertions(case: dict, plan: TopologyPlan) -> None:
    expected = case.get("expected", {})
    counts = expected.get("counts", {})
    if not counts:
        return

    actual = planning_counts(plan)
    errors = []
    for key, expected_value in counts.items():
        if key in actual and actual[key] != expected_value:
            errors.append(
                {
                    "severity": "error",
                    "code": "assertion_failed",
                    "path": f"expected.counts.{key}",
                    "message": f"Expected {expected_value}, got {actual[key]}",
                }
            )
    if errors:
        raise TestCaseValidationError(errors)


def _delete_plan_graph(plan: TopologyPlan) -> None:
    """
    Delete a plan and dependent DIET planning objects in safe order.
    """
    PlanServerConnection.objects.filter(server_class__plan=plan).delete()
    SwitchPortZone.objects.filter(switch_class__plan=plan).delete()
    PlanSwitchClass.objects.filter(plan=plan).delete()
    PlanServerClass.objects.filter(plan=plan).delete()
    GenerationState.objects.filter(plan=plan).delete()
    plan.delete()


def _apply_test_fixtures(fixtures: dict) -> None:
    """Bootstrap test-isolation objects from test_fixtures block (v2 only)."""
    from dcim.models import InterfaceTemplate

    for mfr_slug in {
        item.get("manufacturer")
        for section in (fixtures.get("device_types", []) or [])
        for item in [section]
        if item.get("manufacturer")
    } | {
        item.get("manufacturer")
        for item in (fixtures.get("module_types", []) or [])
        if item.get("manufacturer")
    }:
        from dcim.models import Manufacturer
        Manufacturer.objects.get_or_create(
            slug=mfr_slug,
            defaults={"name": mfr_slug},
        )

    from dcim.models import DeviceType, Manufacturer
    from netbox_hedgehog.models.topology_planning import DeviceTypeExtension

    for item in fixtures.get("device_types", []) or []:
        mfr_slug = item["manufacturer"]
        mfr = Manufacturer.objects.get(slug=mfr_slug)
        dt, _ = DeviceType.objects.get_or_create(
            slug=item["slug"],
            defaults={"manufacturer": mfr, "model": item["model"]},
        )
        for tpl in item.get("interface_templates", []) or []:
            InterfaceTemplate.objects.get_or_create(
                device_type=dt,
                name=tpl["name"],
                defaults={"type": tpl.get("type", "other")},
            )
        dte_data = item.get("device_type_extension")
        if dte_data:
            DeviceTypeExtension.objects.get_or_create(
                device_type=dt,
                defaults={
                    "hedgehog_roles": dte_data.get("hedgehog_roles", []),
                    "uplink_ports": dte_data.get("uplink_ports"),
                    "native_speed": dte_data.get("native_speed"),
                    "supported_breakouts": dte_data.get("supported_breakouts", []),
                },
            )

    from dcim.models import ModuleType, Manufacturer
    for item in fixtures.get("module_types", []) or []:
        mfr_slug = item["manufacturer"]
        mfr = Manufacturer.objects.get(slug=mfr_slug)
        ModuleType.objects.get_or_create(
            manufacturer=mfr,
            model=item["model"],
        )

    from netbox_hedgehog.models.topology_planning import BreakoutOption
    for item in fixtures.get("breakout_options", []) or []:
        BreakoutOption.objects.get_or_create(
            breakout_id=item["breakout_id"],
            defaults={
                "from_speed": item.get("from_speed", 0),
                "logical_ports": item.get("logical_ports", 1),
                "logical_speed": item.get("logical_speed", 0),
            },
        )


def _resolve_v2_switch_refs(spec: dict) -> tuple[dict, dict, list[dict]]:
    """
    Resolve slug-based references for v2 switch classes and zones.
    Returns (switch_type_map, breakout_map, errors).
    switch_type_map: switch_class_id -> (DeviceTypeExtension, fabric_class)
    breakout_map: breakout_id_str -> BreakoutOption
    """
    from dcim.models import DeviceType
    from netbox_hedgehog.models.topology_planning import BreakoutOption, DeviceTypeExtension

    errors: list[dict] = []
    dte_map: dict[str, object] = {}

    for item in spec.get("switch_classes", []) or []:
        sc_id = item.get("switch_class_id", "?")
        slug = item.get("device_type")
        if not slug:
            continue
        try:
            dt = DeviceType.objects.get(slug=slug)
        except DeviceType.DoesNotExist:
            errors.append({
                "severity": "error", "code": "missing_reference",
                "path": f"spec.switch_classes[{sc_id}].device_type",
                "message": f"DeviceType with slug '{slug}' not found",
            })
            continue
        try:
            dte = DeviceTypeExtension.objects.get(device_type=dt)
        except DeviceTypeExtension.DoesNotExist:
            errors.append({
                "severity": "error", "code": "missing_dte",
                "path": f"spec.switch_classes[{sc_id}].device_type",
                "message": f"No DeviceTypeExtension for DeviceType '{slug}'",
            })
            continue
        dte_map[sc_id] = dte

    breakout_map: dict[str, object] = {}
    for item in spec.get("switch_port_zones", []) or []:
        bo_id = item.get("breakout_option")
        if not bo_id or bo_id in breakout_map:
            continue
        try:
            bo = BreakoutOption.objects.get(breakout_id=bo_id)
            breakout_map[bo_id] = bo
        except BreakoutOption.DoesNotExist:
            zone_name = item.get("zone_name", "?")
            errors.append({
                "severity": "error", "code": "missing_reference",
                "path": f"spec.switch_port_zones[{zone_name}].breakout_option",
                "message": f"BreakoutOption with breakout_id '{bo_id}' not found",
            })

    return dte_map, breakout_map, errors


def _resolve_v2_server_refs(spec: dict) -> tuple[dict, dict, list[dict]]:
    """
    Resolve slug-based references for v2 server classes and NICs.
    Returns (server_dt_map, module_type_map, errors).
    """
    from dcim.models import DeviceType, Manufacturer, ModuleType

    errors: list[dict] = []
    server_dt_map: dict[str, object] = {}

    for item in spec.get("server_classes", []) or []:
        sc_id = item.get("server_class_id", "?")
        slug = item.get("server_device_type")
        if not slug:
            continue
        try:
            dt = DeviceType.objects.get(slug=slug)
            server_dt_map[sc_id] = dt
        except DeviceType.DoesNotExist:
            errors.append({
                "severity": "error", "code": "missing_reference",
                "path": f"spec.server_classes[{sc_id}].server_device_type",
                "message": f"DeviceType with slug '{slug}' not found",
            })

    module_type_map: dict[tuple, object] = {}
    for item in spec.get("server_nics", []) or []:
        mt_ref = item.get("module_type")
        if not isinstance(mt_ref, dict):
            continue
        mfr_slug = mt_ref.get("manufacturer")
        model = mt_ref.get("model")
        key = (mfr_slug, model)
        if key in module_type_map:
            continue
        try:
            mfr = Manufacturer.objects.get(slug=mfr_slug)
        except Manufacturer.DoesNotExist:
            errors.append({
                "severity": "error", "code": "missing_reference",
                "path": f"spec.server_nics.module_type.manufacturer",
                "message": f"Manufacturer with slug '{mfr_slug}' not found",
            })
            continue
        try:
            mt = ModuleType.objects.get(manufacturer=mfr, model=model)
            module_type_map[key] = mt
        except ModuleType.DoesNotExist:
            errors.append({
                "severity": "error", "code": "missing_reference",
                "path": f"spec.server_nics.module_type",
                "message": f"ModuleType '{model}' for manufacturer '{mfr_slug}' not found",
            })

    return server_dt_map, module_type_map, errors


@transaction.atomic
def _apply_v2_case(case: dict, *, clean: bool = False, prune: bool = False) -> TopologyPlan:
    """Apply a validated v2-format case dict."""
    from netbox_hedgehog.services._fabric_utils import _legacy_fabric_name_to_class

    metadata = case["metadata"]
    case_id = metadata["case_id"]
    spec = case["spec"]
    plan_cfg = spec.get("plan", {})
    plan_name = plan_cfg["name"]
    plan_status = plan_cfg.get("status", "draft")
    plan_description = plan_cfg.get("description", "")

    # Bootstrap test fixtures before reference resolution
    fixtures = case.get("test_fixtures")
    if fixtures:
        _apply_test_fixtures(fixtures)

    # Resolve all slug-based references; raise on first batch of errors
    dte_map, breakout_map, sw_errors = _resolve_v2_switch_refs(spec)
    server_dt_map, module_type_map, srv_errors = _resolve_v2_server_refs(spec)
    all_errors = sw_errors + srv_errors
    if all_errors:
        raise TestCaseValidationError(all_errors)

    owned_plans = list(_owned_case_filter(case_id).order_by("id"))
    if clean and owned_plans:
        for old in owned_plans:
            _delete_plan_graph(old)
        owned_plans = []

    name_match = TopologyPlan.objects.filter(name=plan_name).first()
    if name_match and (
        name_match.custom_field_data.get("managed_by") != "yaml"
        or name_match.custom_field_data.get("yaml_case_id") != case_id
    ):
        raise TestCaseValidationError([{
            "severity": "error", "code": "ownership_conflict",
            "path": "spec.plan.name",
            "message": f"Plan name '{plan_name}' is already used by non-YAML-managed data.",
        }])

    if owned_plans:
        plan = owned_plans[0]
        plan.name = plan_name
        plan.status = plan_status
        plan.description = plan_description
    else:
        plan = TopologyPlan(name=plan_name, status=plan_status, description=plan_description)

    cf = dict(plan.custom_field_data or {})
    cf["managed_by"] = "yaml"
    cf["yaml_case_id"] = case_id
    plan.custom_field_data = cf
    plan.save()

    # Upsert switch classes
    switch_map = {}
    declared_switch_ids = set()
    for item in spec.get("switch_classes", []) or []:
        sc_id = item["switch_class_id"]
        declared_switch_ids.add(sc_id)
        dte = dte_map.get(sc_id)
        fabric_name = item.get("fabric_name", "")
        fabric_class = item.get("fabric_class") or _legacy_fabric_name_to_class(fabric_name)
        sw, _ = PlanSwitchClass.objects.update_or_create(
            plan=plan, switch_class_id=sc_id,
            defaults={
                "fabric_name": fabric_name,
                "fabric_class": fabric_class,
                "hedgehog_role": item.get("hedgehog_role", ""),
                "device_type_extension": dte,
                "uplink_ports_per_switch": item.get("uplink_ports_per_switch"),
                "mclag_pair": item.get("mclag_pair", False),
                "override_quantity": item.get("override_quantity"),
                "topology_mode": item.get("topology_mode", ""),
                "redundancy_type": item.get("redundancy_type", ""),
                "redundancy_group": item.get("redundancy_group", ""),
            },
        )
        switch_map[sc_id] = sw

    # Upsert port zones
    declared_zone_keys = set()
    for item in spec.get("switch_port_zones", []) or []:
        sc_id = item["switch_class"]
        zone_name = item["zone_name"]
        declared_zone_keys.add((sc_id, zone_name))
        switch = switch_map.get(sc_id)
        if not switch:
            raise TestCaseValidationError([{
                "severity": "error", "code": "unknown_reference",
                "path": f"spec.switch_port_zones[{zone_name}].switch_class",
                "message": f"Unknown switch_class ref '{sc_id}'",
            }])
        bo_id = item.get("breakout_option")
        breakout = breakout_map.get(bo_id) if bo_id else None
        SwitchPortZone.objects.update_or_create(
            switch_class=switch, zone_name=zone_name,
            defaults={
                "zone_type": item["zone_type"],
                "port_spec": item.get("port_spec", ""),
                "breakout_option": breakout,
                "allocation_strategy": item.get("allocation_strategy", "sequential"),
                "priority": item.get("priority", 100),
            },
        )

    # Build zone_map for connection resolution
    zone_map = {
        f"{z.switch_class.switch_class_id}/{z.zone_name}": z
        for z in SwitchPortZone.objects.filter(
            switch_class__in=list(switch_map.values())
        ).select_related("switch_class")
    }

    # Upsert server classes
    server_map = {}
    declared_server_ids = set()
    for item in spec.get("server_classes", []) or []:
        sc_id = item["server_class_id"]
        declared_server_ids.add(sc_id)
        dt = server_dt_map.get(sc_id)
        sc, _ = PlanServerClass.objects.update_or_create(
            plan=plan, server_class_id=sc_id,
            defaults={
                "description": item.get("description", ""),
                "category": item.get("category", ""),
                "quantity": item.get("quantity", 0),
                "gpus_per_server": item.get("gpus_per_server", 0),
                "server_device_type": dt,
            },
        )
        server_map[sc_id] = sc

    # Upsert server NICs
    nic_map: dict[tuple[str, str], PlanServerNIC] = {}
    for item in spec.get("server_nics", []) or []:
        sc_id = item["server_class"]
        nic_id = item["nic_id"]
        server = server_map.get(sc_id)
        if not server:
            raise TestCaseValidationError([{
                "severity": "error", "code": "unknown_reference",
                "path": f"spec.server_nics[{nic_id}].server_class",
                "message": f"Unknown server_class ref '{sc_id}'",
            }])
        mt_ref = item.get("module_type")
        mt = module_type_map.get((mt_ref.get("manufacturer"), mt_ref.get("model"))) if isinstance(mt_ref, dict) else None
        nic_obj, _ = PlanServerNIC.objects.update_or_create(
            server_class=server, nic_id=nic_id,
            defaults={"module_type": mt, "description": item.get("description", "")},
        )
        nic_map[(sc_id, nic_id)] = nic_obj

    if prune and len(owned_plans) > 1:
        for old in owned_plans[1:]:
            _delete_plan_graph(old)

    return plan


def _ensure_transceiver_bays(plan) -> None:
    """Give the inventory *this case* introduced its transceiver bays.

    A case file may create its own DeviceTypes and NIC ModuleTypes through
    ``reference_data`` / ``test_fixtures``.  Those are not part of the bundled
    catalog that ``load_diet_reference_data`` readies, so without this the first
    generation after ingest fails preflight with "Transceiver bays missing"
    (#626).  Whoever creates the inventory owns readying it.

    Scoped to *plan* deliberately.  The global catalog scope would also ready
    NIC ModuleTypes referenced by unrelated plans, which would let ingesting one
    case silently add ModuleBayTemplates to another plan's inventory -- and those
    templates change what every future Device of that type instantiates.  Both
    the switch and NIC scopes are narrowed, not just NICs.

    Idempotent, so repeat ingests stay safe.
    """
    from netbox_hedgehog.management.commands.populate_transceiver_bays import (
        plan_scope,
        populate_bays,
    )

    device_types, module_types = plan_scope(plan)
    populate_bays(device_types=device_types, module_types=module_types)


@transaction.atomic
def apply_case(
    case: dict,
    *,
    clean: bool = False,
    prune: bool = False,
    reference_mode: str = "ensure",
) -> TopologyPlan:
    """
    Apply one validated YAML case into DIET planning models.
    """
    # CAGE37 C02/C03: inspect the RAW payload before normalization so layout
    # authoring cannot be normalized away and V1 equality stays exactly typed.
    raw_module_type_attrs = _guard_raw_nic_layout_authoring(case)
    case = validate_case_dict(case)

    if case.get("apiVersion") == "diet/v2":
        plan = _apply_v2_case(case, clean=clean, prune=prune)
        _ensure_transceiver_bays(plan)
        return plan

    case_id = case["meta"]["case_id"]
    plan_name = case["plan"]["name"]
    plan_status = case["plan"]["status"]
    plan_description = case["plan"].get("description", "")
    # mesh_ip_pool is no longer a TopologyPlan field (removed in DIET-317).
    # Silently ignore it if present in legacy YAML (backward-compat transition shim).

    _validate_reference_data(case, reference_mode)
    refs = _ensure_reference_data(case, reference_mode, raw_module_type_attrs)

    owned_plans = list(_owned_case_filter(case_id).order_by("id"))
    if clean and owned_plans:
        for old_plan in owned_plans:
            _delete_plan_graph(old_plan)
        owned_plans = []

    # Conflict: a plan with this name exists but is not YAML-managed for this case.
    name_match = TopologyPlan.objects.filter(name=plan_name).first()
    if name_match and (
        name_match.custom_field_data.get("managed_by") != "yaml"
        or name_match.custom_field_data.get("yaml_case_id") != case_id
    ):
        raise TestCaseValidationError(
            [
                {
                    "severity": "error",
                    "code": "ownership_conflict",
                    "path": "plan.name",
                    "message": f"Plan name '{plan_name}' is already used by non-YAML-managed data.",
                    "hint": "Rename the plan or mark ownership explicitly.",
                }
            ]
        )

    if owned_plans:
        plan = owned_plans[0]
        plan.name = plan_name
        plan.status = plan_status
        plan.description = plan_description
    else:
        plan = TopologyPlan(
            name=plan_name,
            status=plan_status,
            description=plan_description,
        )

    cf = dict(plan.custom_field_data or {})
    cf["managed_by"] = "yaml"
    cf["yaml_case_id"] = case_id
    plan.custom_field_data = cf
    plan.save()

    # Upsert switch classes.
    switch_map = {}
    declared_switch_ids = set()
    for item in case.get("switch_classes", []):
        switch_id = item["switch_class_id"]
        declared_switch_ids.add(switch_id)
        fabric_name = item.get("fabric_name")
        legacy_fabric = item.get("fabric")
        fabric_class = item.get("fabric_class")
        if fabric_name is None and legacy_fabric is not None:
            fabric_name = legacy_fabric
        if fabric_name is None:
            fabric_name = ""
        if not fabric_name:
            raise TestCaseValidationError(
                [
                    {
                        "severity": "error",
                        "code": "invalid_value",
                        "path": f"switch_classes[{switch_id}].fabric_name",
                        "message": "fabric_name must be a non-blank string",
                    }
                ]
            )
        if legacy_fabric is not None and fabric_name != legacy_fabric:
            raise TestCaseValidationError(
                [
                    {
                        "severity": "error",
                        "code": "invalid_value",
                        "path": f"switch_classes[{switch_id}]",
                        "message": "fabric and fabric_name must match when both are provided",
                    }
                ]
            )
        if not fabric_class:
            fabric_class = _legacy_fabric_name_to_class(fabric_name)
        dte_ref = item.get("device_type_extension")
        dte = refs["device_type_extensions"].get(dte_ref) if dte_ref else None
        if not dte:
            raise TestCaseValidationError(
                [
                    {
                        "severity": "error",
                        "code": "unknown_reference",
                        "path": f"switch_classes[{switch_id}].device_type_extension",
                        "message": f"Unknown device_type_extension ref '{dte_ref}'",
                    }
                ]
            )
        topology_mode = item.get("topology_mode", "")
        if topology_mode == "prefer-mesh":
            raise TestCaseValidationError(
                [
                    {
                        "severity": "error",
                        "code": "invalid_value",
                        "path": f"switch_classes[{switch_id}].topology_mode",
                        "message": (
                            "topology_mode 'prefer-mesh' is no longer supported. "
                            "Use 'mesh' for explicit manual mesh topology."
                        ),
                    }
                ]
            )
        sw, _ = PlanSwitchClass.objects.update_or_create(
            plan=plan,
            switch_class_id=switch_id,
            defaults={
                "fabric_name": fabric_name,
                "fabric_class": fabric_class,
                "hedgehog_role": item.get("hedgehog_role", ""),
                "device_type_extension": dte,
                "uplink_ports_per_switch": item.get("uplink_ports_per_switch"),
                "mclag_pair": item.get("mclag_pair", False),
                "override_quantity": item.get("override_quantity"),
                "topology_mode": topology_mode,
                "redundancy_type": item.get("redundancy_type", ""),
                "redundancy_group": item.get("redundancy_group", ""),
            },
        )
        switch_map[switch_id] = sw

    # Upsert port zones.
    declared_zone_keys = set()
    for item in case.get("switch_port_zones", []):
        switch_id = item["switch_class"]
        zone_name = item["zone_name"]
        declared_zone_keys.add((switch_id, zone_name))
        switch = switch_map.get(switch_id)
        breakout = refs["breakout_options"].get(item.get("breakout_option")) if item.get("breakout_option") else None
        if not switch:
            raise TestCaseValidationError(
                [
                    {
                        "severity": "error",
                        "code": "unknown_reference",
                        "path": f"switch_port_zones[{zone_name}].switch_class",
                        "message": f"Unknown switch_class ref '{switch_id}'",
                    }
                ]
            )
        # Resolve optional transceiver_module_type FK for this zone.
        xcvr_zone_ref = item.get("transceiver_module_type")
        if xcvr_zone_ref is not None:
            xcvr_zone_mt = refs["module_types"].get(xcvr_zone_ref)
            if xcvr_zone_mt is None:
                raise TestCaseValidationError(
                    [
                        {
                            "severity": "error",
                            "code": "unknown_reference",
                            "path": f"switch_port_zones[{zone_name}].transceiver_module_type",
                            "message": f"Unknown module_type ref '{xcvr_zone_ref}'",
                        }
                    ]
                )
            if not (xcvr_zone_mt.profile_id and xcvr_zone_mt.profile and
                    xcvr_zone_mt.profile.name == 'Network Transceiver'):
                raise TestCaseValidationError(
                    [
                        {
                            "severity": "error",
                            "code": "invalid_value",
                            "path": f"switch_port_zones[{zone_name}].transceiver_module_type",
                            "message": (
                                f"ModuleType '{xcvr_zone_mt.model}' does not have the "
                                "'Network Transceiver' profile."
                            ),
                        }
                    ]
                )
        else:
            xcvr_zone_mt = None

        SwitchPortZone.objects.update_or_create(
            switch_class=switch,
            zone_name=zone_name,
            defaults={
                "zone_type": item["zone_type"],
                "port_spec": item["port_spec"],
                "breakout_option": breakout,
                "allocation_strategy": item.get("allocation_strategy", "sequential"),
                "priority": item.get("priority", 100),
                "transceiver_module_type": xcvr_zone_mt,
            },
        )

    # Build zone_map: "switch_class_id/zone_name" -> SwitchPortZone
    zone_map = {
        f"{z.switch_class.switch_class_id}/{z.zone_name}": z
        for z in SwitchPortZone.objects.filter(
            switch_class__in=list(switch_map.values())
        ).select_related('switch_class')
    }

    # Second pass: resolve peer_zone references (Option A — explicit surrogate uplink target).
    # Done after zone_map is built so forward references within the same case resolve correctly.
    for item in case.get("switch_port_zones", []):
        raw_peer = item.get("peer_zone")
        if not raw_peer:
            continue
        switch_id = item["switch_class"]
        zone_name = item["zone_name"]
        this_zone = zone_map.get(f"{switch_id}/{zone_name}")
        target_zone = zone_map.get(raw_peer)
        if not this_zone:
            continue
        if not target_zone:
            raise TestCaseValidationError(
                [
                    {
                        "severity": "error",
                        "code": "unknown_reference",
                        "path": f"switch_port_zones[{zone_name}].peer_zone",
                        "message": f"Unknown peer_zone reference '{raw_peer}' (expected 'switch_class_id/zone_name')",
                    }
                ]
            )
        if this_zone.peer_zone_id != target_zone.pk:
            this_zone.peer_zone = target_zone
            this_zone.save(update_fields=['peer_zone', 'last_updated'])

    # Upsert server classes.
    server_map = {}
    declared_server_ids = set()
    for item in case.get("server_classes", []):
        server_id = item["server_class_id"]
        declared_server_ids.add(server_id)
        dt_ref = item.get("server_device_type")
        device_type = refs["device_types"].get(dt_ref) if dt_ref else None
        if not device_type:
            raise TestCaseValidationError(
                [
                    {
                        "severity": "error",
                        "code": "unknown_reference",
                        "path": f"server_classes[{server_id}].server_device_type",
                        "message": f"Unknown device_type ref '{dt_ref}'",
                    }
                ]
            )
        sc, _ = PlanServerClass.objects.update_or_create(
            plan=plan,
            server_class_id=server_id,
            defaults={
                "description": item.get("description", ""),
                "category": item.get("category", ""),
                "quantity": item.get("quantity", 0),
                "gpus_per_server": item.get("gpus_per_server", 0),
                "server_device_type": device_type,
            },
        )
        server_map[server_id] = sc

    # Upsert server_nics (DIET-294 NIC-first model).
    # Maps (server_class_id, nic_id) → PlanServerNIC instance.
    nic_map: dict[tuple[str, str], PlanServerNIC] = {}
    declared_nic_keys: set[tuple[str, str]] = set()
    for item in case.get("server_nics", []):
        server_id = item["server_class"]
        nic_id = item["nic_id"]
        declared_nic_keys.add((server_id, nic_id))
        server = server_map.get(server_id)
        if not server:
            raise TestCaseValidationError(
                [
                    {
                        "severity": "error",
                        "code": "unknown_reference",
                        "path": f"server_nics[{nic_id}].server_class",
                        "message": f"Unknown server_class ref '{server_id}'",
                    }
                ]
            )
        mt_ref = item.get("module_type")
        module_type = refs["module_types"].get(mt_ref) if mt_ref else None
        if not module_type:
            raise TestCaseValidationError(
                [
                    {
                        "severity": "error",
                        "code": "unknown_reference",
                        "path": f"server_nics[{nic_id}].module_type",
                        "message": f"Unknown module_type ref '{mt_ref}'",
                    }
                ]
            )
        nic_obj, _ = PlanServerNIC.objects.update_or_create(
            server_class=server,
            nic_id=nic_id,
            defaults={
                "module_type": module_type,
                "description": item.get("description", ""),
            },
        )
        nic_map[(server_id, nic_id)] = nic_obj

    # Upsert connections.
    declared_conn_keys = set()
    from django.core.exceptions import ValidationError as DjangoValidationError
    for item in case.get("server_connections", []):
        server_id = item["server_class"]
        conn_id = item["connection_id"]
        declared_conn_keys.add((server_id, conn_id))

        # Reject deprecated target_switch_class key (clean break)
        if "target_switch_class" in item:
            raise TestCaseValidationError(
                [
                    {
                        "severity": "error",
                        "code": "deprecated_key",
                        "path": f"server_connections[{conn_id}].target_switch_class",
                        "message": "target_switch_class is no longer supported. Use target_zone: 'switch_class_id/zone_name'.",
                        "hint": "Replace with target_zone: 'sw_id/zone_name'",
                    }
                ]
            )

        server = server_map.get(server_id)

        raw_zone = item.get("target_zone")
        if not raw_zone:
            raise TestCaseValidationError(
                [
                    {
                        "severity": "error",
                        "code": "missing_field",
                        "path": f"server_connections[{conn_id}].target_zone",
                        "message": "target_zone is required. Use format: 'switch_class_id/zone_name'.",
                    }
                ]
            )

        target_zone = zone_map.get(raw_zone)
        if target_zone is None:
            raise TestCaseValidationError(
                [
                    {
                        "severity": "error",
                        "code": "unknown_reference",
                        "path": f"server_connections[{conn_id}].target_zone",
                        "message": f"Unknown target_zone ref '{raw_zone}'. Use format: 'switch_class_id/zone_name'.",
                    }
                ]
            )

        # Reject deprecated nic_module_type key (clean break — same policy as target_switch_class).
        if "nic_module_type" in item:
            raise TestCaseValidationError(
                [
                    {
                        "severity": "error",
                        "code": "deprecated_key",
                        "path": f"server_connections[{conn_id}].nic_module_type",
                        "message": (
                            "nic_module_type is no longer supported (DIET-294). "
                            "Add a server_nics: section and reference it with nic: '<nic_id>'."
                        ),
                        "hint": (
                            "Add server_nics: [{server_class: ..., nic_id: ..., module_type: ...}] "
                            "and set nic: '<nic_id>' on each connection."
                        ),
                    }
                ]
            )

        # Resolve NIC: `nic` field references a nic_id declared in server_nics.
        nic_obj = None
        raw_nic_ref = item.get("nic")

        if raw_nic_ref:
            nic_obj = nic_map.get((server_id, raw_nic_ref))
            if not nic_obj:
                raise TestCaseValidationError(
                    [
                        {
                            "severity": "error",
                            "code": "unknown_reference",
                            "path": f"server_connections[{conn_id}].nic",
                            "message": (
                                f"Unknown nic ref '{raw_nic_ref}' for server_class '{server_id}'. "
                                "Ensure a matching entry exists in server_nics."
                            ),
                        }
                    ]
                )

        if not server or not target_zone or not nic_obj:
            raise TestCaseValidationError(
                [
                    {
                        "severity": "error",
                        "code": "unknown_reference",
                        "path": f"server_connections[{conn_id}]",
                        "message": (
                            f"Could not resolve server_class, target_zone, or NIC for connection "
                            f"(server={server_id!r}, target_zone={raw_zone!r}, nic={raw_nic_ref!r})"
                        ),
                    }
                ]
            )

        # Resolve optional transceiver_module_type FK for this connection.
        xcvr_conn_ref = item.get("transceiver_module_type")
        if xcvr_conn_ref is not None:
            xcvr_conn_mt = refs["module_types"].get(xcvr_conn_ref)
            if xcvr_conn_mt is None:
                raise TestCaseValidationError(
                    [
                        {
                            "severity": "error",
                            "code": "unknown_reference",
                            "path": f"server_connections[{conn_id}].transceiver_module_type",
                            "message": f"Unknown module_type ref '{xcvr_conn_ref}'",
                        }
                    ]
                )
        else:
            xcvr_conn_mt = None

        # Build-validate-save pattern: run full_clean() before persisting so that
        # model-level constraints (e.g. alternating requires redundancy_type) are
        # enforced on the ingest path, not just through forms/API.
        conn_defaults = {
            "connection_name": item.get("connection_name", ""),
            "nic": nic_obj,
            "port_index": item.get("port_index", 0),
            "ports_per_connection": item["ports_per_connection"],
            "hedgehog_conn_type": item.get("hedgehog_conn_type", "unbundled"),
            "distribution": item.get("distribution", ""),
            "target_zone": target_zone,
            "speed": item["speed"],
            "rail": item.get("rail"),
            "port_type": item.get("port_type", ""),
            "transceiver_module_type": xcvr_conn_mt,
        }
        try:
            conn = PlanServerConnection.objects.get(
                server_class=server, connection_id=conn_id
            )
            for k, v in conn_defaults.items():
                setattr(conn, k, v)
        except PlanServerConnection.DoesNotExist:
            conn = PlanServerConnection(
                server_class=server, connection_id=conn_id, **conn_defaults
            )
        try:
            conn.full_clean()
        except DjangoValidationError as exc:
            raise TestCaseValidationError(
                [
                    {
                        "severity": "error",
                        "code": "validation_error",
                        "path": f"server_connections[{conn_id}]",
                        "message": str(exc),
                    }
                ]
            )
        conn.save()

    # Prune extra owned plans (if duplicates ever existed).
    if prune and len(owned_plans) > 1:
        for old_plan in owned_plans[1:]:
            _delete_plan_graph(old_plan)

    if prune:
        for sw in PlanSwitchClass.objects.filter(plan=plan).exclude(switch_class_id__in=declared_switch_ids):
            sw.delete()
        for sc in PlanServerClass.objects.filter(plan=plan).exclude(server_class_id__in=declared_server_ids):
            sc.delete()
        for sw in PlanSwitchClass.objects.filter(plan=plan):
            valid_zone_names = {name for sid, name in declared_zone_keys if sid == sw.switch_class_id}
            SwitchPortZone.objects.filter(switch_class=sw).exclude(zone_name__in=valid_zone_names).delete()
        for sc in PlanServerClass.objects.filter(plan=plan):
            valid_conn_ids = {cid for sid, cid in declared_conn_keys if sid == sc.server_class_id}
            PlanServerConnection.objects.filter(server_class=sc).exclude(connection_id__in=valid_conn_ids).delete()

    _ensure_transceiver_bays(plan)

    _run_expected_assertions(case, plan)

    return plan
