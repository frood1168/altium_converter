"""Write a diff-pair plan (`.diffpairs.toml`) into an Altium board: pair objects, DP classes, rules.

Needs `altium_monkey` (the `apply` extra) **with the `Classes6` serializer** -- the fork's main from
2026-10-07 (`1732b02`) on. An older monkey passes `Classes6` through and the DP classes vanish on save
without an error, so that is checked first, and `verify` re-reads the saved board.

What changes on the board: `DifferentialPairs6`, `Classes6`, `Rules6`. The new `DiffPairsRouting`
rules are copies of the board's own (the import's scope-`All` rule), so they carry every key Altium
writes; they go ahead of the board's DP rules, the generic one last. Net classes named `NC_DP_*` and
the rules scoped by them -- the per-layer geometry classes `rules` emitted before pair objects -- are
removed, when the board has them.
"""

from __future__ import annotations

import copy
import hashlib

from .emit import DiffPairPlan

OLD_CLASS_PREFIX = "NC_DP_"


def _unique_id(kind: str, name: str, taken: set[str]) -> str:
    """Altium's 8-letter id, derived from the name (as `altium_drc` does): re-running gives the same board."""
    for salt in range(1000):
        digest = hashlib.sha1(f"{kind}\x1f{name}\x1f{salt}".encode()).digest()
        uid = "".join(chr(65 + b % 26) for b in digest[:8])
        if uid not in taken:
            taken.add(uid)
            return uid
    raise ValueError(f"no free unique id for {kind} {name!r}")


def _mil(value: str) -> float | None:
    v = str(value or "").strip().lower()
    try:
        return float(v.removesuffix("mil")) if v.endswith("mil") else float(v.removesuffix("mm")) / 0.0254
    except ValueError:
        return None


def apply(doc, plan: DiffPairPlan) -> dict:
    """Mutate the loaded board; returns what was done. Raises rather than half-apply."""
    from altium_monkey.altium_pcb_enums import PcbNetClassKind
    from altium_monkey.altium_pcb_rule import AltiumDiffPairLayerMetrics
    from altium_monkey.altium_record_pcb__differential_pair import AltiumPcbDifferentialPair
    from altium_monkey.altium_record_pcb__netclass import AltiumPcbNetClass

    if not hasattr(type(doc), "_serialize_classes"):
        raise RuntimeError("this altium_monkey does not write Classes6 back (no _serialize_classes): the DP classes "
                           "would be dropped on save. Use the fork's main (>= 1732b02) or a branch on it.")
    if doc.differential_pairs:
        raise ValueError(f"the board already has {len(doc.differential_pairs)} pair objects; apply to the import")
    nets = {n.name for n in doc.nets}
    missing = [f"{p.name} ({n})" for p in plan.pairs for n in (p.positive, p.negative) if n not in nets]
    if missing:
        raise ValueError(f"{len(missing)} pair net(s) are not on the board: {', '.join(missing[:10])}")
    clash = sorted(set(plan.classes) & {k.name for k in doc.net_classes})
    clash += sorted({r.name for r in plan.rules} & {r.name for r in doc.rules})
    if clash:
        raise ValueError(f"the board already has classes/rules named {clash}")

    old_classes = [k for k in doc.net_classes
                   if k.kind == PcbNetClassKind.NET and k.name.startswith(OLD_CLASS_PREFIX)]
    quoted = [f"'{k.name}'" for k in old_classes]
    old_rules = [r for r in doc.rules
                 if any(q in f"{r.scope1_expression} {r.scope2_expression}" for q in quoted)]
    other = sorted({r.rule_kind for r in old_rules} - {"DiffPairsRouting", "Width"})
    if other:
        raise ValueError(f"an {OLD_CLASS_PREFIX}* class scopes {other} rules too; remove those by hand first")
    doc.net_classes = [k for k in doc.net_classes if not any(k is o for o in old_classes)]
    doc.rules = [r for r in doc.rules if not any(r is o for o in old_rules)]

    dpr = [r for r in doc.rules if r.rule_kind == "DiffPairsRouting"]
    generic = next((r for r in dpr if r.scope1_expression.strip() == "All"), dpr[0] if dpr else None)
    if generic is None:
        raise ValueError("the board has no DiffPairsRouting rule to copy the record from")

    for p in plan.pairs:
        doc.differential_pairs.append(AltiumPcbDifferentialPair.create(
            name=p.name, positive_net_name=p.positive, negative_net_name=p.negative))
    taken = {str(x.unique_id or "") for x in [*doc.rules, *doc.net_classes, *doc.differential_pairs]}
    for name, members in plan.classes.items():
        doc.net_classes.append(AltiumPcbNetClass(
            name=name, kind=PcbNetClassKind.DIFF_PAIR, members=list(members), member_count=len(members),
            unique_id=_unique_id("DiffPairClass", name, taken)))
    new = []
    for r in plan.rules:
        x = copy.deepcopy(generic)
        x.name, x.scope1_expression, x.scope2_expression = r.name, r.scope, "All"
        x.unique_id = _unique_id("DiffPairsRouting", r.name, taken)
        x.comment, x.enabled = r.comment, True
        x.minimum_limit, x.maximum_limit, x.preferred_gap = r.minimum_limit, r.maximum_limit, r.preferred_gap
        x.max_uncoupled_length = r.max_uncoupled_length
        if x.impedance_profile_driven:               # explicit widths and gaps, not a stackup profile; a
            x.impedance_profile_driven = False       # template without the key keeps it absent, as Altium wrote it
        for pre, m in r.layers.items():
            x.layer_metrics[pre] = AltiumDiffPairLayerMetrics(**m)
        new.append(x)
    order = new + [r for r in dpr if r is not generic] + [generic]
    for i, r in enumerate(order, 1):
        r.priority = i
    doc.rules = [r for r in doc.rules if r.rule_kind != "DiffPairsRouting"] + order

    # Altium checks a pair's gap with Clearance. Only the All|All rules are sure to reach two pair tracks;
    # scoped ones (polygons, pad classes, components) would need a scope evaluator, so they are not judged.
    gaps = [g for r in plan.rules for m in r.layers.values() if (g := _mil(m["preferred_gap"])) is not None]
    generic = []
    for r in doc.rules:
        if (r.rule_kind == "Clearance" and r.enabled is not False
                and r.scope1_expression.strip() == r.scope2_expression.strip() == "All"):
            gap = _mil(getattr(r, "gap", "") or getattr(r, "generic_clearance", ""))
            if gap is not None:
                generic.append((r.name, gap))
    wide = [f"{n} {g:g} mil (All | All)" for n, g in generic if gaps and g > min(gaps)]
    return {"pairs": len(plan.pairs), "classes": {c: len(m) for c, m in plan.classes.items()},
            "rules": [(r.priority, r.name, r.scope1_expression) for r in order],
            "removed_classes": [k.name for k in old_classes],
            "removed_rules": [(r.rule_kind, r.name) for r in old_rules],
            "smallest_gap_mil": min(gaps) if gaps else None, "generic_clearances": generic, "wider_clearances": wide}


def verify(path: str, plan: DiffPairPlan) -> list[str]:
    """Re-read the saved board; every difference from the plan, or [] -- the artifact, not the exit code."""
    from altium_monkey import AltiumPcbDoc
    from altium_monkey.altium_pcb_enums import PcbNetClassKind

    rd = AltiumPcbDoc.from_file(path)
    problems = []
    pairs = {p.name: (p.positive_net_name, p.negative_net_name) for p in rd.differential_pairs}
    for p in plan.pairs:
        if pairs.get(p.name) != (p.positive, p.negative):
            problems.append(f"pair {p.name}: {pairs.get(p.name)!r}")
    classes = {k.name: list(k.members) for k in rd.net_classes if k.kind == PcbNetClassKind.DIFF_PAIR}
    for name, members in plan.classes.items():
        if sorted(classes.get(name, [])) != sorted(members):
            problems.append(f"DP class {name}: {len(classes.get(name, []))} members read back, {len(members)} planned")
    rules = {r.name: r for r in rd.rules if r.rule_kind == "DiffPairsRouting"}
    for r in plan.rules:
        x = rules.get(r.name)
        if x is None:
            problems.append(f"rule {r.name} missing")
            continue
        if (x.scope1_expression, x.priority) != (r.scope, r.priority):
            problems.append(f"rule {r.name}: scope/priority {x.scope1_expression!r}/{x.priority}")
        for pre, m in r.layers.items():
            got = vars(x.layer_metrics.get(pre)) if pre in x.layer_metrics else {}
            if any(got.get(k) != v for k, v in m.items()):
                problems.append(f"rule {r.name} {pre}: {got} read back")
    left = [k.name for k in rd.net_classes if k.name.startswith(OLD_CLASS_PREFIX)]
    if left:
        problems.append(f"{OLD_CLASS_PREFIX}* classes left: {left}")
    return problems
