"""
Hedgehog Fabric (hhfab) CLI integration for wiring validation (Issue #159).

This module provides helpers to invoke `hhfab validate` for validating
generated wiring YAML diagrams against Hedgehog's authoritative schema.

Execution Model:
    hhfab requires an initialized working directory with:
    - fab.yaml (created by `hhfab init --dev`)
    - include/ directory (for YAML files to validate)
    - result/ directory (for validation outputs)

    The validate_yaml function:
    1. Creates a temporary working directory
    2. Runs `hhfab init --dev` to initialize it
    3. Writes YAML to <tmp>/include/<name>.yaml
    4. Runs `hhfab validate` with cwd in that directory
    5. Cleans up the temporary directory
"""

import subprocess
import tempfile
import os
import shutil
from pathlib import Path
from typing import Tuple

import yaml


def validate_fabric_config(fabric_yaml: str) -> list:
    """Check the supplied context contains only Fabric documents, without echoing it.

    Empty separator documents are allowed. Native hhfab remains responsible for
    Fabric semantics, references and compatibility with the wiring.

    Returns the parsed list of Fabric CRD dicts, so a caller that already
    validated its input gets the parsed documents for free (e.g. to embed via
    generate_yaml_for_plan(..., fabric_config=...) instead of supplying this
    content as a second, separate file to hhfab -- see validate_plan_yaml).
    """
    try:
        documents = list(yaml.safe_load_all(fabric_yaml))
    except yaml.YAMLError:
        raise ValueError("Fabric configuration is not valid YAML.") from None
    fabrics = [document for document in documents if document is not None]
    if not fabrics:
        raise ValueError("Fabric configuration must contain at least one Fabric object.")
    if any(
        not isinstance(document, dict)
        or document.get('kind') != 'Fabric'
        or document.get('apiVersion') != 'wiring.githedgehog.com/v1beta1'
        for document in fabrics
    ):
        raise ValueError(
            "Fabric configuration must contain only wiring.githedgehog.com/v1beta1 "
            "Fabric objects, not fab.yaml or other wiring objects."
        )
    return fabrics


def is_hhfab_available() -> bool:
    """
    Check if hhfab CLI is available in PATH.

    Returns:
        True if hhfab is installed and executable, False otherwise
    """
    try:
        result = subprocess.run(
            ['which', 'hhfab'],
            capture_output=True,
            text=True,
            timeout=5
        )
        return result.returncode == 0
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False


def validate_yaml(yaml_content: str, timeout: int = 60, *, fabric_yaml=None) -> Tuple[bool, str, str]:
    """
    Validate Hedgehog wiring YAML using `hhfab validate`.

    Creates a temporary hhfab working directory, initializes it with
    `hhfab init --dev`, writes YAML to include/, and runs validation.

    Args:
        yaml_content: YAML string to validate
        timeout: Command timeout in seconds (default: 60 - includes init time)
        fabric_yaml: Optional caller-supplied Fabric definitions. Their original
            UTF-8 bytes are validated alongside the unchanged wiring. No Fabric
            settings or deployment values are inferred when this is omitted.

    Returns:
        Tuple of (success, stdout, stderr):
        - success: True if validation passed, False if failed or hhfab unavailable
        - stdout: Standard output from hhfab command
        - stderr: Standard error from hhfab command (or helpful message if not installed)

    Example:
        >>> success, stdout, stderr = validate_yaml(yaml_content)
        >>> if not success:
        ...     print(f"Validation failed: {stderr}")
    """
    if fabric_yaml is not None:
        try:
            validate_fabric_config(fabric_yaml)
        except ValueError as exc:
            return False, "", str(exc)

    # Check if hhfab is available
    if not is_hhfab_available():
        return (
            False,
            "",
            "hhfab CLI not found in PATH. Install with: curl -fsSL https://i.hhdev.io/hhfab | bash"
        )

    # Create temporary working directory
    workdir = None
    try:
        workdir = tempfile.mkdtemp(prefix='hhfab_validate_')
        workdir_path = Path(workdir)

        # Set up environment with writable HOME for hhfab cache
        hhfab_env = os.environ.copy()
        hhfab_env['HOME'] = workdir

        # Initialize hhfab working directory
        init_result = subprocess.run(
            ['hhfab', 'init', '--dev'],
            cwd=workdir,
            env=hhfab_env,
            capture_output=True,
            text=True,
            timeout=30
        )

        if init_result.returncode != 0:
            # Clean up temp directory before returning
            shutil.rmtree(workdir)
            return (
                False,
                init_result.stdout,
                f"hhfab init failed: {init_result.stderr}"
            )

        # Write YAML to include/ directory
        include_dir = workdir_path / 'include'
        include_dir.mkdir(exist_ok=True)

        yaml_file = include_dir / 'wiring.yaml'
        yaml_file.write_bytes(yaml_content.encode('utf-8'))
        if fabric_yaml is not None:
            # Both inputs are written after init: caller bytes never become Go
            # templates, and an explicit Fabric is never synthesized or renamed.
            (include_dir / 'validation-fabric.yaml').write_bytes(fabric_yaml.encode('utf-8'))

        # Run hhfab validate from the working directory
        validate_result = subprocess.run(
            ['hhfab', 'validate'],
            cwd=workdir,
            env=hhfab_env,
            capture_output=True,
            text=True,
            timeout=timeout
        )

        # Clean up temp directory
        shutil.rmtree(workdir)

        # Return result
        return (
            validate_result.returncode == 0,
            validate_result.stdout,
            validate_result.stderr
        )

    except subprocess.TimeoutExpired:
        # Clean up temp directory on timeout
        if workdir and os.path.exists(workdir):
            try:
                shutil.rmtree(workdir)
            except Exception:
                pass

        return (
            False,
            "",
            f"hhfab validate command timed out after {timeout} seconds"
        )

    except Exception as e:
        # Clean up temp directory on error
        if workdir and os.path.exists(workdir):
            try:
                shutil.rmtree(workdir)
            except Exception:
                pass

        return (
            False,
            "",
            f"Error running hhfab validate: {str(e)}"
        )


def validate_plan_yaml(plan, *, fabric_yaml=None) -> Tuple[bool, str, str, str]:
    """
    Generate and validate wiring YAML for a TopologyPlan.

    Convenience wrapper that generates YAML from a plan and validates it.

    Args:
        plan: TopologyPlan instance
        fabric_yaml: Optional explicit Fabric CRD YAML. When given, its
            documents are embedded as the plan's Fabric CRD(s) in the
            generated wiring itself (replacing the generator's built-in
            default), rather than supplied to hhfab as a second, separate
            file -- the generated wiring always carries exactly one set of
            Fabric CRDs, so there is nothing for hhfab to see as a
            duplicate "fabrics.wiring.githedgehog.com default already
            exists" resource.

    Returns:
        Tuple of (success, yaml_content, stdout, stderr):
        - success: True if validation passed, False otherwise
        - yaml_content: Generated YAML string
        - stdout: Standard output from hhfab command
        - stderr: Standard error from hhfab command

    Example:
        >>> from netbox_hedgehog.models.topology_planning import TopologyPlan
        >>> plan = TopologyPlan.objects.get(pk=1)
        >>> success, yaml_str, stdout, stderr = validate_plan_yaml(plan)
    """
    from .yaml_generator import generate_yaml_for_plan

    fabric_config = validate_fabric_config(fabric_yaml) if fabric_yaml is not None else None

    # Generate YAML, embedding the caller's Fabric CRD(s) in place of the
    # built-in default when supplied.
    yaml_content = generate_yaml_for_plan(plan, fabric_config=fabric_config)

    # Validate the single, self-contained artifact.
    success, stdout, stderr = validate_yaml(yaml_content)

    return success, yaml_content, stdout, stderr
