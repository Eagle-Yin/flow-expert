"""Deprecated compatibility shim for archived acceptance governance.

The case-specific implementation lives only in
``legacy/flow_expert_core/real_case_governance.py`` and is not part of the
product runtime or release package.  Production entrypoints never import this
module; it exists solely so historical test imports resolve in a checkout.
"""
from __future__ import annotations

from legacy.flow_expert_core.real_case_governance import (  # noqa: F401
    REAL_CASE_IDS,
    RealCaseGovernanceError,
    assert_allowed_real_case,
    validate_confirmed_real_cases,
)

__all__ = [
    "REAL_CASE_IDS", "RealCaseGovernanceError",
    "assert_allowed_real_case", "validate_confirmed_real_cases",
]
