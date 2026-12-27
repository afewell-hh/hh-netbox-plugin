"""Runtime helpers for YAML case application."""

from __future__ import annotations

from pathlib import Path

from django.db import transaction

from .ingest import apply_case, check_case_history
from .loader import discover_case_files, list_case_ids as _list_case_ids, load_case


def list_case_ids(root: str | Path | None = None) -> list[str]:
    return _list_case_ids(root=root)


def apply_case_id(
    case_id: str,
    *,
    root: str | Path | None = None,
    clean: bool = False,
    prune: bool = False,
    reference_mode: str = "ensure",
):
    case = load_case(case_id, root=root)
    return apply_case(
        case,
        clean=clean,
        prune=prune,
        reference_mode=reference_mode,
    )


@transaction.atomic
def apply_all_cases(
    *,
    root: str | Path | None = None,
    clean: bool = False,
    prune: bool = False,
    reference_mode: str = "ensure",
):
    cases = [(path.stem, load_case(path.stem, root=root)) for path in discover_case_files(root=root)]
    for _, case in cases:
        check_case_history(case)

    applied = []
    for case_id, case in cases:
        plan = apply_case(
            case,
            clean=clean,
            prune=prune,
            reference_mode=reference_mode,
        )
        applied.append((case_id, plan))
    return applied

