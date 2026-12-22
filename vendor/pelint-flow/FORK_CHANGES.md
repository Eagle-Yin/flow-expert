# pelint-flow fork changes (vendor copy, upstream VERSION 3.2.0)

This directory is a vendored copy of `pelint-flow` 3.2.0 (MIT License, see `LICENSE`;
upstream `VERSION` and `LICENSE` are kept byte-identical). The original source
directory was only read, never modified.

## Round 13 — E-ALT-4 multi-jump semantics (faithful 8-activity flow2)

The upstream engine forced **activity-level 1-out/1-in jump bijection**
(`stage_jump_gate` + audit A23/A24/A25). Faithful flow2 has 003 with three return
sources (004/005/006) and 008 with two return exits (007/005), so it was blocked
with `DUP_JUMPIN`. Round 13 extends the semantics in the vendored copy only:

**New invariant (E-ALT-4).** Each `loop` edge is one independent
`(owner activity -> target activity)` jump pair. An activity may have multiple
jump-outs to *different* targets and multiple jump-ins from *different* sources;
the multiset of TO pairs must equal the multiset of FROM pairs with no duplicate
pair. The legacy 1-out/1-in behaviour is the special case. All modifications are
gated by feature detection: when no activity has >1 jump-in/jump-out
(`multi_jump == False`), the old layout/routing/rendering code paths run
unchanged and the old employee sample stays byte-identical
(PNG `0a9d59fc…`, routes_all `0c6c87ab…`, audit `ba96b337…`).

Changed engine files (7 of 19 copied; other 12 including `LICENSE`, `VERSION`,
`flowaudit.py`, `fa_common.py`, `fa_checks_b.py` are byte-identical to upstream):

### 1. `fg_layout.py`
- `stage_loops`: unique TO ids (`TO_<target>` when only one jump-in, otherwise
  `TO_<target>_<owner>`).
- `stage_jump_gate`: fail-closed per-edge validation — target/owner must be
  activities, source must be a branch hex, owner must be a direct predecessor
  activity of that branch hex, no self-jump, jump must be backward, and
  `(owner,target)` must not repeat (`JUMP_*`, `SELF_JUMP`, `DUP_JUMP_PAIR`).
- `stage_jump_circles`: multiple FROM circles on one activity are shrunk and
  stacked vertically inside the activity height around the activity centre line
  (index `(n-1)//2` is centred so same-row inbound edges can enter a FROM
  circle with zero bends, A33; odd n matches the original 3-circle positions),
  gap 6px to the activity left edge (A26); single FROM keeps legacy geometry.
- `stage_coords`: adaptive term height for long termination labels (A10);
  hexagons with different sources into the same target align to the target row
  instead of being stacked as siblings (A39).
- `stage_loop_hex_place` (new, multi_jump only): loop-only branch hexes move to
  their target activity row when free; if the source column's routing band is
  needed by another source's long-haul descent, term and loop hex are packed
  top/bottom inside their own lane instead.
- `stage_term_clear` (new, multi_jump only): safety shift for a term that would
  still overlap another node box.

### 2. `r15_base.py` / `router15.py`
- `RouteCtx.entry` / `build_entries`: for a target with multiple FROM circles,
  incoming edges are assigned distinct FROM circles' left-edge centres (A11
  explicitly allows entering a FROM circle); single-FROM targets keep the old
  endpoint.
- `stage_collect/order/build/long_haul/hex_to_act/sibling/inflow_align`:
  honour the per-edge entry point (kept inactive on legacy graphs).
- `_start_entry_path` (new): Start (term, band=up) split into a multi-FROM target
  picks a deterministic 4-bend path around boxes/existing routes to a FROM
  circle, respecting A29/A33 bounds.
- `stage_sibling` / `stage_hex_to_act`: on multi-jump graphs do not overwrite an
  already clean detour with a straight line through another node.

### 3. `fg_render.py` / `fa_checks_c.py`
- Small FROM circles (`h < 40`) render their owner label with a scaled font
  (the "跳入" caption is omitted); A10 measures it with the same formula and a
  narrower inner padding for very small circles.
- A31: multiple scene hexes may target the same **activity** only when they come
  from **distinct source activities** (flow2: 005→EVT_E13→007 and
  006→EVT_E17→007); same-source duplicate branches, hex→hex, and multi-hex to
  non-activity targets stay red.
- A10: small FROM circle text metric (legacy 46px FROM/term formulas unchanged).

### 4. `flowgen.py`
- `iface` is included in `routes_all.json` nodes when the graph is multi-jump or
  compiled by `FlowSpecCompiler` (diagnostic/faithful audit needs it); legacy
  hand-written samples keep the old whitelist so `routes_all.json` remains
  byte-identical to the old golden.

### 5. `fa_checks_a.py` (audit rules A07/A11/A23/A24/A25)
- A07: pair TO/FROM by `(owner, target)` / `(label, attach)` instead of id parsing.
- A11: FROM x lookup uses `attach` (fallback to legacy id parsing).
- A23: every FROM attaches to an activity, owner is an activity, no duplicate
  owner on the same target, FROM circles on one target must not overlap.
- A24: every TO owner/target is an activity, `src_hex` is a hex and has the owner
  as predecessor, 1-in/0-out wires, no duplicate `(owner,target)` pair.
- A25: multiset equality of TO and FROM pairs, equal counts, no duplicate pairs.
- Detail strings for passing legacy samples are unchanged (old audit.json hash
  stays identical). Every new failure mode has a red counterexample in
  `tests/flow_expert_core/test_flow_engine8.py`.

## Round 8 changes retained
- `router15.py`: endpoint-segment protection, y-overlap-based vertical dedup,
  downstream interface riser corridor selection.
- `fg_layout.py`: optional `min_layer` layout hint (legacy graphs unaffected).
- `flowgen.py`: `iface` whitelisting (see above, now conditional).

## Round 8 result retained separately (13-activity `rework_loop`)
The Round8 13-activity solution still passes 53/0 under the vendored engine and is
preserved in `research/flow2/flow_engine_fork/round8_13activity/`; the primary
`flow2.spec.json` / `out_flow2/` are now the faithful 8-activity artifacts.

Patch diff and verification evidence: `research/flow2/flow_engine_fork/`,
`round13_8activity_report.md`, `engine_run.json`.

## Round 22 generic cross-platform font discovery
- Added `font_resolver.py`; `fa_common.py` and `fg_common.py` now discover
  readable CJK system fonts on Windows, macOS and Linux, with explicit
  `PELINT_FONT` / `PELINT_FONT_BOLD` override.
- Missing/invalid fonts fail explicitly (`FontUnavailableError`) instead of
  silently using Pillow's CJK-incomplete default font.
- Geometry/audit semantics are unchanged; legacy sample outputs remain
  byte-identical (`test_flow_engine8`, `test_flow_engine_fork`).
