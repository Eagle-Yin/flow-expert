#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Thin stdio MCP entry for the portable Flow Expert Agent Plugin.

All tool behaviour stays in the existing ``flow_expert_core.mcp_server``
service. This file only makes that package importable and forwards ``main()``;
it contains no business logic, no model integration and no network code.
"""
from __future__ import annotations

import sys
from pathlib import Path


def _core_parent_candidates() -> tuple[Path, ...]:
    here = Path(__file__).resolve()
    # Workspace layout:
    #   <root>/plugins/flow-expert-agent-plugin/server/flow_expert_mcp.py
    # Future bundled layout:
    #   <root>/flow_expert_core/ + <root>/server/flow_expert_mcp.py
    return (here.parents[3], here.parents[1])


def main() -> int:
    for candidate in _core_parent_candidates():
        if (candidate / "flow_expert_core" / "__init__.py").is_file():
            if str(candidate) not in sys.path:
                sys.path.insert(0, str(candidate))
            break
    try:
        from flow_expert_core import mcp_server
    except ImportError as exc:
        sys.stderr.write(
            "flow-expert MCP launcher: flow_expert_core is not importable; "
            "keep this package under <root>/plugins/ or put <root> on PYTHONPATH\n"
        )
        sys.stderr.write(f"{type(exc).__name__}: {exc}\n")
        return 2
    return int(mcp_server.main() or 0)


if __name__ == "__main__":
    raise SystemExit(main())
