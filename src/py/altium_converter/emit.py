"""Observed constraints -> `altium_drc` master TOML, `altium_netclass` TOML, and a diff-pair plan.

Pure text in, text out: no `altium_drc` / `altium_netclass` / `altium_monkey` import, so this
module stays standalone. The first two files are the siblings' own formats (`[[rule]]` +
`[rule.values]`; `[class.NAME] members`), written the way their writers write them, and the
tests parse the result back with `tomllib` and, when the siblings are checked out beside this
repo, with `altium_drc`'s own scope parser.

Differential pairs
------------------
Pairs are driven the way Altium drives them: a **pair object** per measured pair, **DP
classes**, and one ``DiffPairsRouting`` rule per class scoped
``InDifferentialPairClass('<class>')`` -- what the PCB panel and the Differential Pairs Editor
navigate by. A ``DiffPairsRouting`` rule holds a width *and* a gap for every layer
(``TOPLAYER_/MIDLAYERn_/BOTTOMLAYER_`` keys), so one rule covers a pair's whole route, and
Altium checks pair-net width against it rather than against a Width rule. Neither sibling
tool can create pair objects, so the plan goes to its own file (`diffpairs_toml`) and
`altium-converter pairs` writes it into a board (`pairs_apply`).

Classes are by function, from the pair name (`DP_CLASS_PATTERNS`). A class rule carries the
geometry of its largest family of pairs that agree layer by layer; pairs routed to another
geometry (VCU118: PCIe lanes at 7.2/4.8 mil among FMC lanes at 6.0/9.0) also join an exception
class ``<class>_2`` whose rule comes first. (Replaces the per-layer ``NC_DP_<layer>_W_G`` net
classes scoped ``InNetClass() And OnLayer()``, from before pair objects could be written.)

Everything is an *estimate of what the router was held to* (the report's "rule est."), so
each emitted rule says where its numbers came from. Review before merging.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field

MIL = 0.0254

# A class this thin is a measurement artefact, not a routing rule.
MIN_COUPLED_MM = 2.0
# Diff-pair geometry tolerance on the emitted min/max, relative. Observed values are rounded
# by the measurement grid and by mm -> mil, so an exact min == max would fail its own copper.
DEFAULT_TOL = 0.02
# Style / layer evidence below this is noise (a handful of vias is not a via rule).
MIN_VIA_COUNT = 10
MIN_SAMPLES = 20
# DP classes by function, from the pair name: (class, regex), first match wins. Clocks first, so
# `GBTCLK0_M2C` is a clock and not a receive lane; FMC `_M2C`/`_C2M` lanes are RX/TX.
DP_CLASS_PATTERNS: list[tuple[str, str]] = [
    ("DP_CLOCKS", r"CLK|CLOCK|^OSC$|^OUT\d|^FOUT|^REF_DIV"),
    ("DP_SYSREF_SYNC", r"SYSREF|SYNC"),
    ("DP_SERDES_RX", r"(^|[_\-])RX|M\dC(_|$)"),
    ("DP_SERDES_TX", r"(^|[_\-])TX|C\dM(_|$)"),
    ("DP_FMC_LA", r"(^|_)LA\d"),
    ("DP_FMC_HA", r"(^|_)H[AB]\d"),
    ("DP_MEMORY", r"(^|_)(DQS|QK|DK|CK)\d*$"),
    ("DP_ETHERNET", r"ENET|ETH|SGMII|MDI"),
    ("DP_USB", r"USB"),
    ("DP_SENSE", r"SNS|SENSE|SYSMON|^DX$"),
]
DP_OTHER = "DP_OTHER"
# The rules' max uncoupled length: Altium's default (the source carries no constraint for it).
MAX_UNCOUPLED_MIL = 500.0


@dataclass
class Rule:
    kind: str
    name: str
    scope1: str
    scope2: str
    values: dict[str, str]
    comment: str = ""
    layer: str = "TOP"
    enabled: bool = True
    priority: int = 0


@dataclass
class DiffPair:
    name: str
    positive: str
    negative: str
    geometry: dict[str, tuple[float, float, float]] = field(default_factory=dict)  # layer -> (W mm, G mm, coupled mm)
    uncoupled_mm: float = 0.0


@dataclass
class DiffPairRule:
    name: str
    scope: str
    priority: int
    comment: str
    layers: dict[str, dict[str, str]]       # 'TOPLAYER' -> {minimum_width, ..., maximum_gap}, mil strings
    minimum_limit: str
    maximum_limit: str
    preferred_gap: str
    max_uncoupled_length: str = f"{MAX_UNCOUPLED_MIL:g}mil"


@dataclass
class DiffPairPlan:
    layers: dict[str, str] = field(default_factory=dict)              # source copper layer -> key prefix
    pairs: list[DiffPair] = field(default_factory=list)
    classes: dict[str, list[str]] = field(default_factory=dict)       # DP class -> pair names
    rules: list[DiffPairRule] = field(default_factory=list)           # priority order
    skipped: list[dict] = field(default_factory=list)                 # pairs with no object, and why
    notes: list[str] = field(default_factory=list)


@dataclass
class Emission:
    rules: list[Rule] = field(default_factory=list)
    classes: dict[str, list[str]] = field(default_factory=dict)  # class name -> nets
    notes: list[str] = field(default_factory=list)               # what was not emitted, and why
    nets: list[str] = field(default_factory=list)                # every net on the board, if known
    components: list[str] = field(default_factory=list)
    diffpairs: DiffPairPlan = field(default_factory=DiffPairPlan)


# --------------------------------------------------------------------------- #
# Formatting
# --------------------------------------------------------------------------- #
def mil_str(mm: float) -> str:
    """`'5.906mil'` -- the unit and precision `altium_drc` writes (`format_length`: `.4g` mil)."""
    return f"{mm / MIL:.4g}mil"


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", name)


def _q(s: str) -> str:
    """A Master-TOML basic string (the siblings escape the same way)."""
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _lit(s: str) -> str:
    """A net name as a TOML literal string: Altium overbar names hold literal backslashes."""
    return "'" + s + "'" if "'" not in s and not any(ord(c) < 32 for c in s) else _q(s)


# --------------------------------------------------------------------------- #
# Building
# --------------------------------------------------------------------------- #
def _rule_mm(entry: dict | None) -> float | None:
    if not entry or not entry.get("n"):
        return None
    v = entry.get("rule_mm")
    return float(v) if v else None


def _min_rule(entries: dict, *, contains: str, kinds=None, min_n=MIN_SAMPLES) -> tuple[float, str] | None:
    """Smallest positive rule estimate over `entries` whose key contains `contains`.

    `kinds`: both objects of an `A -> B (region)` key must be in it."""
    best = None
    for key, e in entries.items():
        if contains not in key:
            continue
        if kinds and not all(o.split(" (")[0] in kinds for o in key.split(" -> ")):
            continue
        if (e.get("n") or 0) < min_n:
            continue
        v = _rule_mm(e)
        if v and (best is None or v < best[0]):
            best = (v, key)
    return best


def _on(layer: str, names: dict[str, str]) -> str:
    """`OnLayer('<name>')` in the *target board's* spelling: Altium resolves it against its own stack."""
    return f"OnLayer('{names.get(layer, layer)}')"


def _width_rules(c: dict, rules: list[Rule], notes: list[str], names: dict[str, str]) -> None:
    widths = c.get("widths", {})
    allse: dict[float, float] = {}
    lows, highs = [], []
    for layer, rec in widths.items():
        se = [r for r in rec.get("single_ended", []) if r["share"] >= 0.02]
        if not se:
            continue
        top = se[0]["width_mm"]
        lo, hi = min(r["width_mm"] for r in se), max(r["width_mm"] for r in se)
        lows.append(lo)
        highs.append(hi)
        for r in se:
            allse[r["width_mm"]] = allse.get(r["width_mm"], 0.0) + r["length_mm"]
        rules.append(Rule(
            "Width", f"Width_{_safe(layer)}", _on(layer, names), "All",
            {"minimum_width": mil_str(lo), "preferred_width": mil_str(top), "maximum_width": mil_str(hi)},
            comment=("single-ended widths carrying >=2% of this layer's non-pair length; preferred is "
                     f"the most common ({top:g} mm, {se[0]['share']:.0%}); min/max the extremes"),
            layer=layer))
    if allse:
        pref = max(allse, key=allse.get)
        rules.append(Rule(
            "Width", "Width", "All", "All",
            {"minimum_width": mil_str(min(lows)), "preferred_width": mil_str(pref),
             "maximum_width": mil_str(max(highs))},
            comment="catch-all: extremes of the per-layer rules, preferred = most common overall"))
    else:
        notes.append("no single-ended width data: Width rules not emitted")


def dp_layer_prefix(index: int, count: int) -> str:
    """Copper layer `index` (0 = top, stack order) -> its `DiffPairsRouting` key prefix.

    The per-layer keys are named after Altium's legacy layers -- `TOPLAYER`, `MIDLAYERn` (layer n+1),
    `BOTTOMLAYER` -- and an import of a KiCad board puts `In<n>.Cu` on MidLayer n (`check-layers`)."""
    if index == 0:
        return "TOPLAYER"
    if index == count - 1:
        return "BOTTOMLAYER"
    return f"MIDLAYER{index}"


def pair_name(p: dict) -> str:
    """The pair object's name: the nets' shared stem, Altium's own style (`USBSVC-D_P` -> `USBSVC-D`,
    `CLK_P1` -> `CLK_1`). From the constraints' `pair` pattern, else the P net minus its marker."""
    if p.get("pair"):
        return p["pair"].replace("{P,N}", "").strip("_-") or p["p"]
    return re.sub(r"[_\-]?[Pp+]$", "", p["p"]) or p["p"]


def _majority(items) -> tuple[float, float] | None:
    """The (width, gap) carrying the most coupled length; ties go to the smaller geometry."""
    weight: dict[tuple[float, float], float] = {}
    for w, g, coupled in items:
        weight[(w, g)] = weight.get((w, g), 0.0) + coupled
    return max(weight, key=lambda k: (weight[k], -k[0], -k[1])) if weight else None


def _geometry_families(members: list[DiffPair]) -> list[dict]:
    """Pairs -> families that agree on (width, gap) wherever they share a layer; heaviest first.

    A pair is a partial map layer -> geometry, and two pairs on different layers do not contradict each
    other -- but nor are they evidence of one family. So pairs join by signature, heaviest first, only a
    family already using one of their layers at their geometry (the one sharing most); then families that
    never meet on a layer fold into the heaviest one they do not contradict. Without that order a
    single-layer PCIe lane joined the FMC family and the PCIe lanes on its other layers split off: on
    VCU118 the RX lanes now come out as FMC/QSFP (6.0/9.0 mil) and PCIe (7.2/4.8)."""
    def weight(ps):
        return sum(v[2] for p in ps for v in p.geometry.values())

    def fits(f, geo):
        return all(f["geo"].get(layer, v) == v for layer, v in geo.items())

    def merge(f, geo, ps, w):
        f["geo"].update(geo)
        f["pairs"] += ps
        f["weight"] += w

    sigs: dict[tuple, list[DiffPair]] = {}
    for p in members:
        sigs.setdefault(tuple(sorted((layer, v[:2]) for layer, v in p.geometry.items())), []).append(p)
    families: list[dict] = []
    for sig, ps in sorted(sigs.items(), key=lambda kv: (-weight(kv[1]), kv[0])):
        own = dict(sig)
        near = [f for f in families if fits(f, own) and any(layer in f["geo"] for layer in own)]
        if near:
            merge(max(near, key=lambda f: (sum(layer in f["geo"] for layer in own), f["weight"])), own, ps, weight(ps))
        else:
            families.append({"geo": own, "pairs": list(ps), "weight": weight(ps)})
    folded: list[dict] = []
    for f in sorted(families, key=lambda f: -f["weight"]):
        g = next((g for g in folded if fits(g, f["geo"])), None)
        if g is None:
            folded.append(f)
        else:
            merge(g, f["geo"], f["pairs"], f["weight"])
    return sorted(folded, key=lambda f: -f["weight"])


def _describe(geo: dict[str, tuple[float, float]], prefix: dict[str, str]) -> str:
    """`TOP,BOTTOM 5.5/8.5; MID2,MID19 2.8/8` -- W/G mil, layers sharing a geometry together."""
    by: dict[tuple[float, float], list[str]] = {}
    for layer in prefix:
        if layer in geo:
            by.setdefault(geo[layer], []).append(prefix[layer].replace("LAYER", ""))
    return "; ".join(f"{','.join(ls)} {w / MIL:.1f}/{g / MIL:.1f}" for (w, g), ls in by.items())


def _dp_rule(cls: str, geo: dict[str, tuple[float, float]], members: list[DiffPair], prefix: dict[str, str],
             tol: float, lead: str) -> DiffPairRule:
    layers, weight = {}, {}
    for layer in prefix:                                   # stack order
        if layer not in geo:
            continue
        w, g = geo[layer]
        layers[prefix[layer]] = {
            "minimum_width": mil_str(w * (1 - tol)), "preferred_width": mil_str(w), "maximum_width": mil_str(w * (1 + tol)),
            "minimum_gap": mil_str(g * (1 - tol)), "preferred_gap": mil_str(g), "maximum_gap": mil_str(g * (1 + tol))}
    for p in members:
        for layer, (_, _, coupled) in p.geometry.items():
            gap = geo[layer][1]
            weight[gap] = weight.get(gap, 0.0) + coupled
    gaps = [g for _, g in geo.values()]
    return DiffPairRule(
        name=f"DiffPairsRouting_{cls}", scope=f"InDifferentialPairClass('{cls}')", priority=0,
        comment=f"{lead}; W/G mil: {_describe(geo, prefix)}; +/-{tol:.0%} of the measured value",
        layers=layers, minimum_limit=mil_str(min(gaps) * (1 - tol)), maximum_limit=mil_str(max(gaps) * (1 + tol)),
        preferred_gap=mil_str(max(weight, key=lambda g: (weight[g], -g))))


def diff_pair_plan(c: dict, *, tol: float = DEFAULT_TOL, min_coupled: float = MIN_COUPLED_MM,
                   patterns: list[tuple[str, str]] | None = None) -> DiffPairPlan:
    """Pair objects, DP classes and one `DiffPairsRouting` rule per class, from measured pair geometry.

    A pair's geometry on a layer counts when it ran coupled there for >= `min_coupled` mm. A class's
    members are split into geometry families (`_geometry_families`); its rule carries the heaviest
    family's geometry, and the board's most-used one on layers that family never uses. Each other
    family is also an exception class `<class>_<k>` whose rule -- the class's with the family's
    geometry over it -- comes first. Pairs never coupled anywhere get no object (`skipped`): there is
    no geometry for a rule."""
    order = list(c.get("layers", []))
    prefix = {layer: dp_layer_prefix(i, len(order)) for i, layer in enumerate(order)}
    pats = [(n, re.compile(rx)) for n, rx in (DP_CLASS_PATTERNS if patterns is None else patterns)]
    plan = DiffPairPlan(layers=prefix)
    function: dict[str, str] = {}
    for p in c.get("diffpairs", {}).get("pairs", []):
        name = pair_name(p)
        geo = {layer: (round(g["width_mm"], 4), round(g["gap_mm"], 4), g["coupled_mm"])
               for layer, g in p.get("layers", {}).items()
               if g.get("width_mm") and g.get("gap_mm") and (g.get("coupled_mm") or 0.0) >= min_coupled}
        if not geo:
            plan.skipped.append({"name": name, "positive": p["p"], "negative": p["n"],
                                 "reason": f"never coupled >= {min_coupled:g} mm on a layer: no geometry for a rule"})
            continue
        unknown = sorted(set(geo) - set(prefix))
        if unknown:
            raise ValueError(f"pair {name}: layer(s) {unknown} are not among the constraints' copper layers")
        taken = {q.name for q in plan.pairs}
        if name in taken:
            k = 2
            while f"{name}_{k}" in taken:
                k += 1
            plan.notes.append(f"two pairs reduce to the name {name!r}: {p['p']}/{p['n']} named {name}_{k!s}")
            name = f"{name}_{k}"
        unc = sum(max(0.0, (g.get("length_mm") or 0.0) - (g.get("coupled_mm") or 0.0)) for g in p["layers"].values())
        plan.pairs.append(DiffPair(name, p["p"], p["n"], geo, round(unc, 2)))
        function[name] = next((n for n, rx in pats if rx.search(name)), DP_OTHER)
    if not plan.pairs:
        plan.notes.append("no differential pairs with a measured coupled run: no pair objects, DP classes or "
                          "DiffPairsRouting rules")
        return plan

    board = {layer: _majority(p.geometry[layer] for p in plan.pairs if layer in p.geometry) for layer in order}
    board = {layer: v for layer, v in board.items() if v}
    first, rest = [], []
    for cls in [n for n, _ in pats] + [DP_OTHER]:
        members = [p for p in plan.pairs if function[p.name] == cls]
        if not members or cls in plan.classes:
            continue
        families = _geometry_families(members)
        main, others = families[0], families[1:]
        geo = {**board, **main["geo"]}
        plan.classes[cls] = [p.name for p in members]
        for k, g in enumerate(others, 2):
            sub = f"{cls}_{k}"
            plan.classes[sub] = [p.name for p in members if p in g["pairs"]]
            first.append(_dp_rule(sub, {**geo, **g["geo"]}, g["pairs"], prefix, tol,
                                  f"{len(g['pairs'])} pair(s) of {cls} routed to other geometry"))
        rest.append(_dp_rule(cls, geo, main["pairs"], prefix, tol,
                             f"{len(members)} pairs by name" + (f", {len(main['pairs'])} at this geometry" if others else "")))
    plan.rules = first + rest
    for i, r in enumerate(plan.rules, 1):
        r.priority = i
    long_ = [p for p in plan.pairs if p.uncoupled_mm > MAX_UNCOUPLED_MIL * MIL]
    if long_:
        plan.notes.append(f"{len(long_)} pair(s) measured with more than the rules' {MAX_UNCOUPLED_MIL:g} mil max "
                          "uncoupled length (Altium's default; the P net's length off the coupled run): "
                          + ", ".join(f"{p.name} {p.uncoupled_mm / MIL:.0f} mil" for p in long_))
    return plan


def _clearance_rules(c: dict, em: Emission) -> None:
    cl = c.get("clearances", {})
    board = cl.get("board", {})
    if not board:
        em.notes.append("no clearance data: Clearance rules not emitted")
        return
    # Hole-to-copper is its own rule kind; pad<->pad inside a footprint is not a routing clearance.
    copper = {"Track", "Via", "SMD Pad", "TH Pad"}
    open_ = _min_rule(board, contains="(open)", kinds=copper)
    bga = _min_rule(board, contains="(BGA)", kinds=copper)
    if bga and c.get("bga_fields"):
        refs = " Or ".join(f"InComponent('{r}')" for r in c["bga_fields"])
        em.rules.append(Rule(
            "Clearance", "Clearance_BGA", refs, refs,
            {"gap": mil_str(bga[0]), "generic_clearance": mil_str(bga[0])},
            comment=f"tightest observed estimate inside the {len(c['bga_fields'])} BGA fields "
                    f"({', '.join(c['bga_fields'])}): {bga[1]}"))
    if open_:
        em.rules.append(Rule(
            "Clearance", "Clearance", "All", "All",
            {"gap": mil_str(open_[0]), "generic_clearance": mil_str(open_[0])},
            comment=f"tightest observed estimate on the open board: {open_[1]}"))
    em.notes.append("Clearance carries one generic gap per region; the per-object-pair matrix "
                    "(`Track -> Via`, `SMD Pad -> Track`, ...) is in the report, not the rule")


def _via_rule(c: dict, em: Emission) -> None:
    styles = [s for s in c.get("vias", {}).get("styles", []) if s.get("count", 0) >= MIN_VIA_COUNT]
    through = [s for s in styles if s["span"] == "through"]
    if not through:
        em.notes.append("no through-via style with enough samples: RoutingVias not emitted")
        return
    top = max(through, key=lambda s: s["count"])
    em.rules.append(Rule(
        "RoutingVias", "RoutingVias", "All", "All",
        {"via_style": "Through Hole",
         "minimum_width": mil_str(min(s["outer_pad_mm"] for s in through)),
         "preferred_width": mil_str(top["outer_pad_mm"]),
         "maximum_width": mil_str(max(s["outer_pad_mm"] for s in through)),
         "minimum_hole_width": mil_str(min(s["drill_mm"] for s in through)),
         "preferred_hole_width": mil_str(top["drill_mm"]),
         "maximum_hole_width": mil_str(max(s["drill_mm"] for s in through))},
        comment=f"through-hole styles with >={MIN_VIA_COUNT} vias; preferred is the most used "
                f"({top['drill_mm']:g} mm drill / {top['outer_pad_mm']:g} mm pad, {top['count']} vias)"))
    other = [s for s in styles if s["span"] != "through"]
    if other:
        em.notes.append("blind/buried via styles ("
                        + ", ".join(sorted({s["span"] for s in other}))
                        + ") are not emitted: RoutingVias holds one via style")


def _plane_rules(c: dict, em: Emission) -> None:
    pl = c.get("planes", {})
    ant = pl.get("antipad", {})
    # keys look like '02_GND | Via (open) from drill'
    best = _min_rule({k: v for k, v in ant.items() if k.endswith("from drill") and "(open)" in k},
                     contains="from drill")
    if best:
        em.rules.append(Rule(
            "PlaneClearance", "PlaneClearance", "All", "All", {"clearance": mil_str(best[0])},
            comment=f"tightest observed hole-to-plane antipad estimate ({best[1]})"))
    else:
        em.notes.append("no plane antipad data: PlaneClearance not emitted")
    if pl.get("connections"):
        em.notes.append("PolygonConnect (relief spokes / air gap) is measured but the master TOML does not "
                        "carry connect settings: set it from the report's 'Same-net connection style' table")


def build(c: dict, *, tol: float = DEFAULT_TOL, min_coupled: float = MIN_COUPLED_MM,
          layer_names: list[str] | None = None, dp_patterns: list[tuple[str, str]] | None = None) -> Emission:
    """`constraints.json` dict -> rules, net classes, the diff-pair plan, notes. Priority 1 is Altium's top.

    `layer_names`: the target board's copper layer names in stack order. `constraints.json` carries
    the *source's* names (`03_SIG1`), but an Altium import renames them (KiCad's `In2.Cu`), and
    `OnLayer('03_SIG1')` then matches nothing -- silently. Without this the scopes keep the source
    names and a note says so."""
    names: dict[str, str] = {}
    if layer_names is not None:
        if len(layer_names) != len(c.get("layers", [])):
            raise ValueError(f"{len(layer_names)} target layer names for {len(c.get('layers', []))} copper layers")
        names = dict(zip(c["layers"], layer_names))
    em = Emission(nets=list(c.get("nets", [])), components=list(c.get("components", [])))
    if not names:
        em.notes.append("OnLayer scopes use the SOURCE layer names; pass the target board's (`--layers-from`) "
                        "or they will match nothing in Altium")
    # Emit order is priority order within a kind: per-layer Width rules before the catch-all, and
    # Clearance_BGA before the generic Clearance. Pair rules live in the diff-pair plan, not here.
    em.diffpairs = diff_pair_plan(c, tol=tol, min_coupled=min_coupled, patterns=dp_patterns)
    em.notes += em.diffpairs.notes
    _width_rules(c, em.rules, em.notes, names)
    _clearance_rules(c, em)
    _via_rule(c, em)
    _plane_rules(c, em)
    per_kind: dict[str, int] = {}
    for r in em.rules:
        per_kind[r.kind] = per_kind.get(r.kind, 0) + 1
        r.priority = per_kind[r.kind]
    _clearance_vs_pair_gaps(em)
    return em


def _clearance_vs_pair_gaps(em: Emission) -> None:
    """Altium checks the gap inside a pair with Clearance (the DiffPairsRouting gaps steer the router
    only), so a generic clearance wider than a pair's measured gap flags that pair."""
    gen = next((r for r in em.rules if r.kind == "Clearance" and r.scope1 == r.scope2 == "All"), None)
    if gen is None or not em.diffpairs.pairs:
        return
    clr = float(gen.values["gap"].removesuffix("mil")) * MIL
    tight = [p.name for p in em.diffpairs.pairs if min(g for _, g, _ in p.geometry.values()) < clr]
    if tight:
        em.notes.append(f"the generic Clearance ({gen.values['gap']}) is wider than the measured gap of "
                        f"{len(tight)} pair(s) ({', '.join(tight[:8])}{', ...' if len(tight) > 8 else ''}): "
                        "Altium checks a pair's gap with Clearance, so DRC will flag them")


# --------------------------------------------------------------------------- #
# Writing
# --------------------------------------------------------------------------- #
def master_toml(em: Emission, source: str, extracted: str) -> str:
    """The `altium_drc` master format, with a `[board]` table when the constraints carry the namespaces."""
    L = ["# Master PCB design-rule set",
         "# Derived from OBSERVED copper by `altium-converter rules` -- not read from a rule set.",
         "# Every number is an estimate of what the router was held to. Review before merging.",
         "# Differential pairs (pair objects, DP classes, DiffPairsRouting rules) are in the sibling",
         "# .diffpairs.toml, applied by `altium-converter pairs`: this file has no pair rules.",
         "", "[meta]", f"source_board = {_q(source)}", f"extracted = {_q(extracted)}",
         f"rule_count = {len(em.rules)}", 'tool = "altium-converter rules"', ""]
    if em.nets:
        # Enumerated, so `master lint` / `netscope` can tell "no such net or class" from "not told".
        L += [f"# {'-' * 70}", "# Board namespaces the scopes above resolve against.", f"# {'-' * 70}",
              "[board]", 'namespaces = "enumerated"', "nets = [" + ", ".join(_lit(n) for n in em.nets) + "]",
              "components = [" + ", ".join(_lit(n) for n in em.components) + "]", ""]
        for name in sorted(em.classes):
            L += ["[[board.class]]", f"name = {_q(name)}", "kind = 0", "superclass = false",
                  "autogenerated = false", "enabled = true",
                  "members = [" + ", ".join(_lit(n) for n in em.classes[name]) + "]", ""]
    by_kind: dict[str, list[Rule]] = {}
    for r in em.rules:
        by_kind.setdefault(r.kind, []).append(r)
    for kind in sorted(by_kind):
        L += [f"# {'-' * 70}", f"# {kind}  ({len(by_kind[kind])} rule{'s' if len(by_kind[kind]) != 1 else ''})",
              f"# {'-' * 70}"]
        for r in by_kind[kind]:
            L += ["[[rule]]", f"kind = {_q(r.kind)}", f"name = {_q(r.name)}", f"enabled = {str(r.enabled).lower()}",
                  f"priority = {r.priority}", f"scope1 = {_q(r.scope1)}", f"scope2 = {_q(r.scope2)}"]
            if r.comment:
                L.append(f"comment = {_q(r.comment)}")
            L += [f"layer = {_q(r.layer)}", "[rule.values]"]
            for k in sorted(r.values):
                v = r.values[k]
                L.append(f"{k} = {v}" if v in ("true", "false") else f"{k} = {_q(v)}")
            L.append("")
    text = "\n".join(L) + "\n"
    tomllib.loads(text)  # a writer that emits what it cannot read is worse than one that fails
    return text


def netclass_toml(em: Emission, source: str) -> str:
    """The `altium_netclass` format; a `[board]` roster lets `diff` tell a deleted net from an unknown one."""
    L = ["# altium-netclass -- editable net class (NC_) lists.",
         "# Generated by `altium-converter rules`.",
         "# Net names carry Altium's overbar encoding; backslashes are literal. Keep them.", "",
         "schema = 1", f"source = {_lit(source)}", ""]
    for name in sorted(em.classes):
        L += [f"[class.{name}]", "members = ["]
        L += [f"  {_lit(n)}," for n in em.classes[name]]
        L += ["]", ""]
    if em.nets:
        L += ["# Every net on the board when this file was generated. Do not hand-edit.", "[board]",
              "nets = [" + ", ".join(_lit(n) for n in em.nets) + "]", ""]
    text = "\n".join(L)
    tomllib.loads(text)
    return text


_DP_METRICS = ("minimum_width", "preferred_width", "maximum_width", "minimum_gap", "preferred_gap", "maximum_gap")
_DP_CLASS_SCOPE = re.compile(r"^InDifferentialPairClass\('([^']+)'\)$")


def diffpairs_toml(plan: DiffPairPlan, source: str) -> str:
    """The diff-pair plan as an editable file: `altium-converter pairs` applies exactly what it says.

    `[[class]] members` is the membership (edit it to regroup); `[[pair]] measured` and the rule
    comments are for the reader. Lengths are mil strings, the unit Altium writes."""
    L = ["# altium-converter -- differential pairs for Altium: pair objects, DP classes, one DiffPairsRouting",
         "# rule per class. Derived from OBSERVED pair geometry by `altium-converter rules`; review, then:",
         "#   altium-converter pairs <imported.PcbDoc> <this file> <out.PcbDoc>",
         "# A rule holds a width and gap per layer (min/max = the band around the measurement). Classes are by",
         "# function, from the names; <class>_2.. hold members routed to another geometry, and their rules",
         "# come first. Altium checks a pair's gap with Clearance: these gaps steer the router.", "",
         "schema = 1", f"source = {_lit(source)}", 'tool = "altium-converter rules"', "",
         "# source copper layer -> DiffPairsRouting key prefix (stack order)", "[layers]"]
    L += [f"{_q(layer)} = {_q(pre)}" for layer, pre in plan.layers.items()]
    for name, members in plan.classes.items():
        L += ["", "[[class]]", f"name = {_q(name)}", "members = [" + ", ".join(_lit(m) for m in members) + "]"]
    for r in plan.rules:
        L += ["", "[[rule]]", f"name = {_q(r.name)}", f"priority = {r.priority}", f"scope = {_q(r.scope)}",
              f"comment = {_q(r.comment)}", f"minimum_limit = {_q(r.minimum_limit)}",
              f"maximum_limit = {_q(r.maximum_limit)}", f"preferred_gap = {_q(r.preferred_gap)}",
              f"max_uncoupled_length = {_q(r.max_uncoupled_length)}"]
        for pre, m in r.layers.items():
            L += [f"[rule.layers.{pre}]"] + [f"{k} = {_q(m[k])}" for k in _DP_METRICS]
    prefix = plan.layers
    for p in plan.pairs:
        measured = "; ".join(f"{prefix[layer].replace('LAYER', '')} {w / MIL:.1f}/{g / MIL:.1f} mil x {c:.0f} mm"
                             for layer in prefix if layer in p.geometry for w, g, c in [p.geometry[layer]])
        L += ["", "[[pair]]", f"name = {_lit(p.name)}", f"positive = {_lit(p.positive)}",
              f"negative = {_lit(p.negative)}", f"measured = {_q(measured)}", f"uncoupled_mm = {p.uncoupled_mm}"]
    for s in plan.skipped:
        L += ["", "[[skipped]]", f"name = {_lit(s['name'])}", f"positive = {_lit(s['positive'])}",
              f"negative = {_lit(s['negative'])}", f"reason = {_q(s['reason'])}"]
    text = "\n".join(L) + "\n"
    read_diffpairs_toml(text)  # a writer that emits what it cannot read is worse than one that fails
    return text


def read_diffpairs_toml(text: str) -> DiffPairPlan:
    """The file `diffpairs_toml` writes (possibly hand-edited) -> a plan, checked for consistency."""
    d = tomllib.loads(text)
    if d.get("schema") != 1:
        raise ValueError(f"diff-pair file schema {d.get('schema')!r}, expected 1")
    plan = DiffPairPlan(layers=dict(d.get("layers", {})))
    plan.pairs = [DiffPair(p["name"], p["positive"], p["negative"], uncoupled_mm=p.get("uncoupled_mm", 0.0))
                  for p in d.get("pair", [])]
    plan.classes = {k["name"]: list(k["members"]) for k in d.get("class", [])}
    plan.skipped = [dict(s) for s in d.get("skipped", [])]
    for r in d.get("rule", []):
        layers = {pre: {k: str(m[k]) for k in _DP_METRICS} for pre, m in r.get("layers", {}).items()}
        plan.rules.append(DiffPairRule(r["name"], r["scope"], int(r["priority"]), r.get("comment", ""), layers,
                                       r["minimum_limit"], r["maximum_limit"], r["preferred_gap"],
                                       r.get("max_uncoupled_length", f"{MAX_UNCOUPLED_MIL:g}mil")))
    names = [p.name for p in plan.pairs]
    problems = [f"pair {n!r} is listed twice" for n in sorted({n for n in names if names.count(n) > 1})]
    problems += [f"class {c!r} lists {m!r}, which is not a [[pair]]"
                 for c, ms in plan.classes.items() for m in ms if m not in set(names)]
    prefixes = set(plan.layers.values())
    for r in plan.rules:
        m = _DP_CLASS_SCOPE.match(r.scope)
        if m and m[1] not in plan.classes:
            problems.append(f"rule {r.name!r} is scoped to class {m[1]!r}, which is not a [[class]]")
        problems += [f"rule {r.name!r}: layer key {pre!r} is not in [layers]" for pre in r.layers if pre not in prefixes]
    if problems:
        raise ValueError("diff-pair file: " + "; ".join(problems))
    plan.rules.sort(key=lambda r: r.priority)
    return plan


def notes_text(em: Emission) -> str:
    return "\n".join(f"- {n}" for n in em.notes)
