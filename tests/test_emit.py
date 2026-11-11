"""constraints.json -> master rules TOML + diff-pair plan + net class TOML, on a small synthetic result."""

import sys
import tomllib
from pathlib import Path

import pytest

from altium_converter import emit

MIL = 0.0254
OVERBAR = "ST_R" + chr(92) + "S" + chr(92) + "T"   # an Altium overbar name: literal backslashes


def stat(rule_mm, n=100):
    return {"n": n, "min": rule_mm, "rule_mm": rule_mm}


def layer(w, g, cm, length=None):
    return {"width_mm": w, "gap_mm": g, "length_mm": cm if length is None else length, "coupled_mm": cm}


def pair(stem, layers, sep="_"):
    return {"pair": f"{stem}{sep}{{P,N}}", "p": f"{stem}{sep}P", "n": f"{stem}{sep}N", "layers": layers}


def constraints():
    return {
        "schema": "altium_converter.constraints/1", "source": r"C:\x\B.kicad_pcb",
        "layers": ["TOP", "L3", "L5"], "bga_fields": ["U1"],
        "nets": ["A_P", "A_N", "B_P", "B_N", "GND", OVERBAR], "components": ["U1", "R1"],
        "diffpairs": {"pairs": [
            # A: 0.1 mm / 0.15 mm on L3, a different geometry on L5, an uncoupled stub on TOP
            pair("A", {"L3": layer(0.1, 0.15, 50), "L5": layer(0.12, 0.2, 40), "TOP": {"length_mm": 3, "coupled_mm": 0.0}}),
            # B: same geometry as A on L3; 1 mm of coupling on L5 (below the floor) in a 20 mm run
            pair("B", {"L3": layer(0.1, 0.15, 30), "L5": layer(0.5, 0.5, 1.0, length=20)}),
            # receive lanes: two FMC at the class's geometry, two PCIe at another (an exception class)
            pair("FMC_DP0_M2C", {"L3": layer(0.15, 0.23, 60)}),
            pair("FMC_DP1_M2C", {"L3": layer(0.15, 0.23, 60)}),
            pair("PCIE_RX0", {"L3": layer(0.18, 0.12, 20)}),
            pair("PCIE_RX1", {"L3": layer(0.18, 0.12, 20)}),
            # a clock that names M2C: a clock, not a lane
            pair("GBTCLK0_M2C", {"L3": layer(0.1, 0.15, 10)}),
            # never coupled: no pair object
            pair("IN_ADC0", {"TOP": {"length_mm": 5, "coupled_mm": 0.0}}),
            # P/N with no separator
            pair("SYSREF-6OUT", {"TOP": layer(0.14, 0.216, 30)}, sep=""),
        ]},
        "widths": {"TOP": {"single_ended": [
            {"width_mm": 0.15, "length_mm": 900, "share": 0.9, "nets": 3, "nets_with_planes": 0, "examples": []},
            {"width_mm": 0.4, "length_mm": 80, "share": 0.08, "nets": 1, "nets_with_planes": 1, "examples": []},
            {"width_mm": 0.9, "length_mm": 5, "share": 0.005, "nets": 1, "nets_with_planes": 0, "examples": []}]}},
        "vias": {"styles": [
            {"span": "through", "drill_mm": 0.25, "outer_pad_mm": 0.5, "count": 500},
            {"span": "through", "drill_mm": 0.3, "outer_pad_mm": 0.6, "count": 30},
            {"span": "through", "drill_mm": 0.1, "outer_pad_mm": 0.2, "count": 3},
            {"span": "TOP-L3", "drill_mm": 0.1, "outer_pad_mm": 0.2, "count": 90}]},
        "clearances": {"search_mm": 0.5, "board": {
            "Track -> Track (open)": stat(0.1), "Track -> Via (open)": stat(0.12),
            "Track -> Track (BGA)": stat(0.09), "SMD Pad -> SMD Pad (open)": stat(0.08, 3),
            "Via hole -> Track (open)": stat(0.05)}},
        "planes": {"antipad": {"L3 | Via (open) from drill": stat(0.3), "L3 | Via (open) from pad": stat(0.1),
                               "L3 | Via (BGA) from drill": stat(0.2)},
                   "connections": {"L3 | Via": {"direct": 5}}},
    }


@pytest.fixture
def em():
    return emit.build(constraints())


def rule(em, name):
    return next(r for r in em.rules if r.name == name)


def dp_rule(em, cls):
    return next(r for r in em.diffpairs.rules if r.name == f"DiffPairsRouting_{cls}")


def band(mm, tol=0.02):
    return emit.mil_str(mm * (1 - tol)), emit.mil_str(mm), emit.mil_str(mm * (1 + tol))


# --------------------------------------------------------------------------- #
# Differential pairs
# --------------------------------------------------------------------------- #
def test_layer_prefixes_follow_the_stack():
    assert [emit.dp_layer_prefix(i, 22) for i in (0, 1, 2, 20, 21)] == \
        ["TOPLAYER", "MIDLAYER1", "MIDLAYER2", "MIDLAYER20", "BOTTOMLAYER"]


def test_one_pair_object_per_coupled_pair_named_after_the_stem(em):
    dp = em.diffpairs
    assert [p.name for p in dp.pairs] == ["A", "B", "FMC_DP0_M2C", "FMC_DP1_M2C", "PCIE_RX0", "PCIE_RX1",
                                          "GBTCLK0_M2C", "SYSREF-6OUT"]
    assert (dp.pairs[0].positive, dp.pairs[0].negative) == ("A_P", "A_N")
    assert [s["name"] for s in dp.skipped] == ["IN_ADC0"] and "never coupled" in dp.skipped[0]["reason"]


def test_classes_by_function_and_an_exception_class_for_other_geometry(em):
    assert em.diffpairs.classes == {
        "DP_CLOCKS": ["GBTCLK0_M2C"],
        "DP_SYSREF_SYNC": ["SYSREF-6OUT"],
        "DP_SERDES_RX": ["FMC_DP0_M2C", "FMC_DP1_M2C", "PCIE_RX0", "PCIE_RX1"],
        "DP_SERDES_RX_2": ["PCIE_RX0", "PCIE_RX1"],
        "DP_OTHER": ["A", "B"],
    }


def test_a_rule_holds_width_and_gap_on_every_layer_its_pairs_use(em):
    r = dp_rule(em, "DP_OTHER")
    assert r.scope == "InDifferentialPairClass('DP_OTHER')"
    l3, l5 = r.layers["MIDLAYER1"], r.layers["BOTTOMLAYER"]
    assert (l3["minimum_width"], l3["preferred_width"], l3["maximum_width"]) == band(0.1)
    assert (l3["minimum_gap"], l3["preferred_gap"], l3["maximum_gap"]) == band(0.15)
    assert (l5["preferred_width"], l5["preferred_gap"]) == (emit.mil_str(0.12), emit.mil_str(0.2))
    # B's 1 mm on L5 is below the floor, so L5 is A's alone; TOP is the board's (SYSREF's)
    assert r.layers["TOPLAYER"]["preferred_gap"] == emit.mil_str(0.216)
    assert r.minimum_limit == emit.mil_str(0.15 * 0.98) and r.maximum_limit == emit.mil_str(0.216 * 1.02)
    assert r.preferred_gap == emit.mil_str(0.15)          # most coupled length: 80 mm on L3
    assert r.max_uncoupled_length == "500mil"


def test_class_geometry_is_the_majority_and_the_exception_rule_overrides_it(em):
    assert dp_rule(em, "DP_SERDES_RX").layers["MIDLAYER1"]["preferred_gap"] == emit.mil_str(0.23)
    ex = dp_rule(em, "DP_SERDES_RX_2")
    assert ex.scope == "InDifferentialPairClass('DP_SERDES_RX_2')"
    assert (ex.layers["MIDLAYER1"]["preferred_width"], ex.layers["MIDLAYER1"]["preferred_gap"]) == \
        (emit.mil_str(0.18), emit.mil_str(0.12))
    assert ex.layers["BOTTOMLAYER"] == dp_rule(em, "DP_SERDES_RX").layers["BOTTOMLAYER"]


def test_families_join_on_a_shared_layer_before_folding():
    # VCU118's RX shape: FMC lanes on one layer; PCIe lanes on two others plus TOP. A PCIe lane that never
    # meets the FMC lanes on a layer must not join them -- it did, and split the PCIe lanes in two.
    c = {"layers": ["TOP", "L2", "L3", "BOT"], "diffpairs": {"pairs": [
        pair("FMC_DP0_M2C", {"L3": layer(0.15, 0.23, 100)}),
        pair("FMC_DP1_M2C", {"L3": layer(0.15, 0.23, 100)}),
        pair("PCIE_RX0", {"L2": layer(0.18, 0.12, 60), "TOP": layer(0.147, 0.114, 10)}),
        pair("PCIE_RX1", {"L3": layer(0.18, 0.12, 40), "TOP": layer(0.147, 0.114, 10)}),
        pair("FMC_DP2_M2C", {"L2": layer(0.15, 0.23, 30)}),     # meets nobody: folds into the FMC family
    ]}}
    dp = emit.diff_pair_plan(c)
    assert dp.classes["DP_SERDES_RX_2"] == ["PCIE_RX0", "PCIE_RX1"]
    main, ex = (next(r for r in dp.rules if r.name == f"DiffPairsRouting_DP_SERDES_RX{s}") for s in ("", "_2"))
    assert [main.layers[k]["preferred_gap"] for k in ("MIDLAYER1", "MIDLAYER2")] == [emit.mil_str(0.23)] * 2
    assert [ex.layers[k]["preferred_gap"] for k in ("TOPLAYER", "MIDLAYER1", "MIDLAYER2")] == \
        [emit.mil_str(0.114), emit.mil_str(0.12), emit.mil_str(0.12)]


def test_exception_rules_come_first(em):
    assert [(r.priority, r.name) for r in em.diffpairs.rules] == [
        (1, "DiffPairsRouting_DP_SERDES_RX_2"), (2, "DiffPairsRouting_DP_CLOCKS"),
        (3, "DiffPairsRouting_DP_SYSREF_SYNC"), (4, "DiffPairsRouting_DP_SERDES_RX"),
        (5, "DiffPairsRouting_DP_OTHER")]


def test_long_uncoupled_runs_are_noted(em):
    note = next(n for n in em.notes if "max uncoupled" in n)
    assert "B 748 mil" in note and "A " not in note


def test_user_classes_are_tried_first():
    dp = emit.diff_pair_plan(constraints(), patterns=[("DP_PCIE", "^PCIE")] + emit.DP_CLASS_PATTERNS)
    assert dp.classes["DP_PCIE"] == ["PCIE_RX0", "PCIE_RX1"]
    assert dp.classes["DP_SERDES_RX"] == ["FMC_DP0_M2C", "FMC_DP1_M2C"] and "DP_SERDES_RX_2" not in dp.classes


def test_no_pair_rules_or_pair_net_classes_in_the_master(em):
    assert em.classes == {}
    assert not [r for r in em.rules if r.kind == "DiffPairsRouting" or "_DP" in r.name]


def test_a_clearance_wider_than_a_pair_gap_is_noted():
    c = constraints()
    c["clearances"]["board"]["Track -> Track (open)"] = stat(0.13)
    c["clearances"]["board"]["Track -> Via (open)"] = stat(0.14)
    note = next(n for n in emit.build(c).notes if "generic Clearance" in n)
    assert "2 pair(s) (PCIE_RX0, PCIE_RX1)" in note
    assert not any("generic Clearance" in n for n in emit.build(constraints()).notes)


def test_diffpairs_toml_round_trips(em):
    text = emit.diffpairs_toml(em.diffpairs, "B.kicad_pcb")
    back = emit.read_diffpairs_toml(text)
    dp = em.diffpairs
    assert back.layers == dp.layers == {"TOP": "TOPLAYER", "L3": "MIDLAYER1", "L5": "BOTTOMLAYER"}
    assert [(p.name, p.positive, p.negative) for p in back.pairs] == [(p.name, p.positive, p.negative) for p in dp.pairs]
    assert back.classes == dp.classes and back.skipped == dp.skipped
    assert [(r.name, r.scope, r.priority, r.layers, r.minimum_limit, r.maximum_limit, r.preferred_gap,
             r.max_uncoupled_length) for r in back.rules] == \
        [(r.name, r.scope, r.priority, r.layers, r.minimum_limit, r.maximum_limit, r.preferred_gap,
          r.max_uncoupled_length) for r in dp.rules]
    assert 'measured = "MID1 3.9/5.9 mil x 50 mm; BOTTOM 4.7/7.9 mil x 40 mm"' in text


def test_a_hand_edited_file_is_checked(em):
    text = emit.diffpairs_toml(em.diffpairs, "B")
    with pytest.raises(ValueError, match="not a \\[\\[pair\\]\\]"):
        emit.read_diffpairs_toml(text.replace("members = ['GBTCLK0_M2C']", "members = ['GBTCLK9_M2C']"))
    with pytest.raises(ValueError, match="not a \\[\\[class\\]\\]"):
        emit.read_diffpairs_toml(text.replace("InDifferentialPairClass('DP_OTHER')", "InDifferentialPairClass('X')"))


def test_no_pairs_no_plan():
    dp = emit.build({"layers": ["TOP"], "bga_fields": []}).diffpairs
    assert dp.pairs == dp.rules == [] and dp.classes == {}
    emit.read_diffpairs_toml(emit.diffpairs_toml(dp, "B"))


# --------------------------------------------------------------------------- #
# Master rules
# --------------------------------------------------------------------------- #
def test_layer_width_rules_outrank_the_catch_all(em):
    width = [r for r in em.rules if r.kind == "Width"]
    assert [r.priority for r in width] == list(range(1, len(width) + 1))
    names = [r.name for r in width]
    assert names.index("Width_TOP") < names.index("Width")


def test_single_ended_width_ignores_thin_evidence(em):
    v = rule(em, "Width_TOP").values
    assert v["preferred_width"] == emit.mil_str(0.15)
    assert v["maximum_width"] == emit.mil_str(0.4)          # the 0.5 % track is not a rule


def test_clearance_bga_outranks_generic_and_ignores_holes_and_thin_samples(em):
    bga, gen = rule(em, "Clearance_BGA"), rule(em, "Clearance")
    assert bga.priority < gen.priority and bga.scope1 == "InComponent('U1')"
    assert bga.values["gap"] == emit.mil_str(0.09)
    # the 0.05 hole row and the 3-sample 0.08 pad row would both undercut 0.1
    assert gen.values["gap"] == emit.mil_str(0.1)


def test_vias_use_through_styles_with_enough_samples(em):
    v = rule(em, "RoutingVias").values
    assert v["preferred_hole_width"] == emit.mil_str(0.25)
    assert v["minimum_hole_width"] == emit.mil_str(0.25)      # the 3-via style is noise
    assert v["maximum_hole_width"] == emit.mil_str(0.3)
    assert any("blind/buried" in n for n in em.notes)


def test_plane_clearance_is_hole_referenced_open_board(em):
    assert rule(em, "PlaneClearance").values["clearance"] == emit.mil_str(0.3)
    assert any("PolygonConnect" in n for n in em.notes)


def test_missing_sections_are_reported_not_invented():
    em = emit.build({"layers": ["TOP"], "bga_fields": []})
    assert em.rules == [] and em.classes == {}
    assert len(em.notes) >= 4


def test_master_toml_round_trips(em):
    d = tomllib.loads(emit.master_toml(em, "B.kicad_pcb", "2026-10-03"))
    assert d["meta"]["rule_count"] == len(em.rules) == len(d["rule"])
    assert d["board"]["namespaces"] == "enumerated" and OVERBAR in d["board"]["nets"]
    assert "class" not in d["board"]


def test_netclass_toml_round_trips_literal_backslashes():
    em = emit.build(constraints())
    em.classes["NC_X"] = [OVERBAR, "it's"]
    d = tomllib.loads(emit.netclass_toml(em, "B.kicad_pcb"))
    assert d["class"]["NC_X"]["members"] == [OVERBAR, "it's"]
    assert d["board"]["nets"][-1] == OVERBAR and d["schema"] == 1


def test_no_board_table_without_namespaces():
    c = constraints()
    del c["nets"], c["components"]
    em = emit.build(c)
    assert "board" not in tomllib.loads(emit.master_toml(em, "B", "d"))
    assert "board" not in tomllib.loads(emit.netclass_toml(em, "B"))


def test_scopes_parse_with_altium_drcs_own_parser(em):
    sib = Path(__file__).resolve().parents[2] / "altium_drc" / "src" / "py"
    if not sib.is_dir():
        pytest.skip("altium_drc not checked out beside this repo")
    sys.path.insert(0, str(sib))
    try:
        from altium_drc.scopeq import parse_scope
    finally:
        sys.path.remove(str(sib))
    for r in em.rules:
        for s in (r.scope1, r.scope2):
            assert not parse_scope(s).errors, (r.name, s)


def test_layer_names_rename_only_the_scopes():
    em = emit.build(constraints(), layer_names=["F.Cu", "In1.Cu", "B.Cu"])
    assert rule(em, "Width_TOP").scope1 == "OnLayer('F.Cu')"
    assert not any("SOURCE layer names" in n for n in em.notes)
    # pair rules are keyed by stack position, not by name
    assert em.diffpairs.layers == emit.build(constraints()).diffpairs.layers


def test_without_layer_names_the_scopes_say_so():
    assert any("SOURCE layer names" in n for n in emit.build(constraints()).notes)


def test_layer_names_must_match_the_copper_count():
    with pytest.raises(ValueError):
        emit.build(constraints(), layer_names=["F.Cu", "B.Cu"])
