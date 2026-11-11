"""`pairs`: a diff-pair plan written into a real PcbDoc (altium_monkey's m2_emmc example) and read back.

Skipped unless an altium_monkey that writes Classes6 back is importable, e.g.
    uv run --extra test --with-editable ..\\altium_monkey-<branch> python -m pytest
"""

import copy
from pathlib import Path

import pytest

from altium_converter import emit, pairs_apply

monkey = pytest.importorskip("altium_monkey")
from altium_monkey import AltiumPcbDoc  # noqa: E402
from altium_monkey.altium_pcb_enums import PcbNetClassKind  # noqa: E402
from altium_monkey.altium_record_pcb__netclass import AltiumPcbNetClass  # noqa: E402

BOARD = Path(monkey.__file__).resolve().parents[3] / "examples" / "assets" / "projects" / "m2_emmc" / "m2_emmc.PcbDoc"
if not hasattr(AltiumPcbDoc, "_serialize_classes"):
    pytest.skip("this altium_monkey does not write Classes6 back", allow_module_level=True)
if not BOARD.is_file():
    pytest.skip(f"no {BOARD.name} beside this altium_monkey", allow_module_level=True)


def plan():
    def metrics(w, g):
        return {"minimum_width": f"{w - 0.1:g}mil", "preferred_width": f"{w:g}mil", "maximum_width": f"{w + 0.1:g}mil",
                "minimum_gap": f"{g - 0.1:g}mil", "preferred_gap": f"{g:g}mil", "maximum_gap": f"{g + 0.1:g}mil"}

    def rule(cls, prio, top):
        return emit.DiffPairRule(f"DiffPairsRouting_{cls}", f"InDifferentialPairClass('{cls}')", prio, "test",
                                 {"TOPLAYER": metrics(*top), "BOTTOMLAYER": metrics(4, 6)}, "5.9mil", "8.1mil", "6mil")
    return emit.DiffPairPlan(
        layers={"TOP": "TOPLAYER", "BOTTOM": "BOTTOMLAYER"},
        pairs=[emit.DiffPair("D01", "D0", "D1"), emit.DiffPair("CMDCLK", "CMD", "CLK")],
        classes={"DP_A": ["D01", "CMDCLK"], "DP_A_2": ["CMDCLK"]},
        rules=[rule("DP_A_2", 1, (5, 8)), rule("DP_A", 2, (4, 6))])


def test_pairs_classes_and_rules_read_back(tmp_path):
    # against a plain save: monkey's own round trip rewrites ModelsNoEmbed on this example
    AltiumPcbDoc.from_file(str(BOARD)).save(str(tmp_path / "plain.PcbDoc"))
    before = AltiumPcbDoc.from_file(str(tmp_path / "plain.PcbDoc"))._raw_streams
    doc = AltiumPcbDoc.from_file(str(BOARD))
    rep = pairs_apply.apply(doc, plan())
    assert [(p, n) for p, n, _ in rep["rules"]][:2] == [(1, "DiffPairsRouting_DP_A_2"), (2, "DiffPairsRouting_DP_A")]
    assert rep["rules"][-1][1] == "DiffPairsRouting"                   # the board's generic rule goes last
    out = tmp_path / "out.PcbDoc"
    doc.save(str(out))
    assert pairs_apply.verify(str(out), plan()) == []
    after = AltiumPcbDoc.from_file(str(out))._raw_streams
    changed = {k[0] if isinstance(k, tuple) else str(k).split("/")[0] for k in set(before) | set(after)
               if before.get(k) != after.get(k)}
    assert changed <= {"Classes6", "DifferentialPairs6", "Rules6"}


def test_the_old_geometry_classes_and_their_rules_go(tmp_path):
    doc = AltiumPcbDoc.from_file(str(BOARD))
    doc.net_classes.append(AltiumPcbNetClass(name="NC_DP_TOP_W4_G6", kind=PcbNetClassKind.NET,
                                             members=["D2", "D3"], member_count=2, unique_id="QWERTYUI"))
    width = copy.deepcopy(next(r for r in doc.rules if r.rule_kind == "Width"))
    width.name, width.scope1_expression, width.unique_id = "Width_DP_TOP_W4_G6", "InNetClass('NC_DP_TOP_W4_G6')", "ASDFGHJK"
    doc.rules.append(width)
    rep = pairs_apply.apply(doc, plan())
    assert rep["removed_classes"] == ["NC_DP_TOP_W4_G6"] and rep["removed_rules"] == [("Width", "Width_DP_TOP_W4_G6")]
    out = tmp_path / "out.PcbDoc"
    doc.save(str(out))
    assert pairs_apply.verify(str(out), plan()) == []


def test_refuses_rather_than_half_apply():
    doc = AltiumPcbDoc.from_file(str(BOARD))
    bad = plan()
    bad.pairs.append(emit.DiffPair("X", "NOPE_P", "NOPE_N"))
    with pytest.raises(ValueError, match="not on the board"):
        pairs_apply.apply(doc, bad)
    pairs_apply.apply(doc, plan())
    with pytest.raises(ValueError, match="already has 2 pair objects"):
        pairs_apply.apply(doc, plan())
