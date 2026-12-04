"""DocLang parser tests against project-authored token sequences that mimic granite-docling-v2-2b output."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from doclingocr.doclang import DocLangParser, parse_tokens, table_structure
from doclingocr.engine import build_prompt, validate_prompt

FIX = Path(__file__).parent / "fixtures"


def load(name: str) -> list[tuple[str, bool]]:
    data = json.loads((FIX / f"{name}.json").read_text(encoding="utf-8"))
    return [(t, bool(s)) for t, s in data["tokens"]]


def by_type(p: DocLangParser, t: str) -> list[dict]:
    return [e for e in p.elements_json() if e["type"] == t]


def test_code_page_lists_code_and_attributes():
    p = parse_tokens(load("code_list_page"))
    assert p.warnings == []
    els = p.elements_json()
    lst = by_type(p, "list")[0]
    items = by_type(p, "list_item")
    assert len(items) == 6 and all(i["parent"] == lst["id"] for i in items)
    assert lst["bbox"] is None and all(i["bbox"] for i in items)       # boxes sit on the items
    assert items[0]["marker"] == "•"
    assert items[0]["text"].startswith("Converts raw gauge logs")        # marker excluded from text
    code = by_type(p, "code")[0]
    assert code["attrs"]["label"] == "Python"
    assert code["bbox"] == [91, 221, 412, 265]
    assert code["text"].startswith("from tidekit.reader import TideReader")
    footer = by_type(p, "page_footer")[0]
    assert footer["attrs"]["layer"] == "furniture" and footer["text"] == "2"
    # the <layer value="...> attribute tokens are not content
    assert "furniture" not in "".join(e["text"] for e in els)


def test_bbox_tokens_and_ranges_are_consistent():
    toks = load("code_list_page")
    p = parse_tokens(toks)
    for e in p.elements_json():
        assert e["tok_end"] is not None and e["tok_start"] < e["tok_end"] <= len(toks)
        if e["bbox"]:
            # bbox completes on the 4th location token, inside the element's range
            assert toks[e["bbox_tok"]][0].startswith("<location value=")
            assert e["tok_start"] < e["bbox_tok"] < e["tok_end"]
            assert e["bbox_norm"] == [round(v / 512, 5) for v in e["bbox"]]
            x0, y0, x1, y1 = e["bbox"]
            assert x0 <= x1 and y0 <= y1
    # every token is attributed a kind; location tokens are 'loc'
    assert len(p.kinds) == len(toks)
    assert all((k == "loc") == t.startswith("<location value=") for (t, _), k in zip(toks, p.kinds))
    assert p.kinds[-1] == "eos"


def test_table_otsl_spans_and_cell_formulas():
    p = parse_tokens(load("table_page"))  # truncated mid-page on purpose
    tbl = by_type(p, "table")[0]
    cap = by_type(p, "caption")[0]
    assert cap["parent"] == tbl["id"] and cap["text"].startswith("Table 1:")
    t = tbl["table"]
    assert t["num_cols"] == 8 and t["num_rows"] == 8
    cells = {(c["row"], c["col"]): c for c in t["cells"]}
    assert cells[(0, 1)]["header"] and cells[(0, 1)]["text"] == "K"
    assert cells[(1, 0)]["text"] == "base"
    assert cells[(2, 0)]["text"] == "(A)" and cells[(2, 0)]["rowspan"] == 4     # ucel below
    e_row = next(c for c in t["cells"] if c["text"] == "harmonic fit instead of lookup table")
    assert e_row["colspan"] == 7                                                 # six lcel
    # formulas inside header cells are inline formula runs registered on the table
    d_model = cells[(0, 2)]
    marks = {m for s in d_model["spans"] for m in s[2]}
    assert any(m.startswith("f#") for m in marks)
    f = next(m for m in marks if m.startswith("f#"))
    assert tbl["inline_formulas"][f][1] is not None


def test_unterminated_cdata_is_closed_by_end_tag():
    toks = load("twocol_picture_cdata")
    p = parse_tokens(toks)
    assert p.warnings == []
    # the model wrote "<![CDATA[AFTER 18 hours' drift</text>" without "]]>"
    hit = [e for e in p.elements_json() if e["text"] == "AFTER 18 hours' drift"]
    assert hit and all(e["closed"] for e in hit)
    pic = [e for e in by_type(p, "picture") if e["children"]]
    assert pic and pic[0]["attrs"]["label"]
    inner = [e for e in p.elements_json() if e["parent"] == pic[0]["id"] and e["type"] == "text"]
    assert inner and all(e["bbox"] for e in inner)


def test_inline_and_block_formulas():
    p = parse_tokens(load("formula_page"))
    first = p.elements_json()[0]
    assert first["type"] == "text"
    assert len(first["inline_formulas"]) >= 2
    src = "".join(s[1] for s in first["spans"] if "f#1" in s[2])
    assert src == "Q(t)=at^{2}+bt+c"
    blocks = by_type(p, "formula")
    assert blocks and blocks[0]["bbox"] and r"\tag{3}" in blocks[0]["text"]
    # this fixture stops mid-generation: tolerated, flagged, ranges still closed
    assert any("truncated" in w for w in p.warnings)
    assert all(e["tok_end"] is not None for e in p.elements_json())


def test_no_layout_means_no_boxes():
    p = parse_tokens(load("formula_only_nolayout"))
    forms = by_type(p, "formula")
    assert len(forms) == 12
    assert all(f["bbox"] is None and f["bbox_tok"] is None for f in forms)
    assert forms[0]["text"].startswith(r"\text{Mean}")


def test_selfclosing_ldiv_items_and_unicode():
    p = parse_tokens(load("form_german"))
    items = by_type(p, "list_item")
    assert items and all(i["bbox"] for i in items)
    texts = " ".join(e["text"] for e in p.elements_json())
    assert "Wörthfurt" in texts and "Ausrüstungs-Bestellung" in texts


def test_streaming_prefixes_never_crash_and_converge():
    toks = load("table_page")
    for cut in (0, 1, 5, 37, 120, 333, len(toks)):
        p = DocLangParser()
        for t, s in toks[:cut]:
            p.feed(t, s)
        p.finish()
        p.elements_json()
    # incremental dirty snapshots reproduce the final element list
    p = DocLangParser()
    merged = {}
    for t, s in toks:
        p.feed(t, s)
        for e in p.take_dirty():
            merged[e["id"]] = e
    p.finish()
    for e in p.take_dirty():
        merged[e["id"]] = e
    assert [merged[k] for k in sorted(merged)] == p.elements_json()


def test_unknown_tags_and_truncated_attribute():
    toks = [("<doclang>", True), ("<mystery>", True), ('<location value="1"/>', True),
            ('<location value="2"/>', True), ('<location value="3"/>', True), ('<location value="4"/>', True),
            ("hello", False), ("</mystery>", True), ('<layer value="', True), ("furn", False)]
    p = parse_tokens(toks)
    e = p.elements_json()[0]
    assert e["type"] == "mystery" and e["bbox"] == [1, 2, 3, 4] and e["text"] == "hello"
    assert any("unterminated attribute" in w for w in p.warnings)


def test_empty_output():
    p = parse_tokens([("<doclang>", True), ("</doclang>", True), ("<|end_of_text|>", True)])
    assert p.elements_json() == [] and p.warnings == []


def test_table_structure_merges():
    t = {"rows": [[{"kind": "ched", "tok": 0, "spans": []}, {"kind": "lcel", "tok": 1, "spans": []}],
                  [{"kind": "ucel", "tok": 2, "spans": []}, {"kind": "xcel", "tok": 3, "spans": []}]], "cur": []}
    s = table_structure(t)
    assert len(s["cells"]) == 1 and s["cells"][0]["rowspan"] == 2 and s["cells"][0]["colspan"] == 2


@pytest.mark.parametrize("tasks,expected", [
    (None, "<doclang>"),
    (["layout", "ocr"], "<doclang> [<ocr>, <layout>]"),
    (["table"], "<doclang> [<table>]"),
])
def test_build_prompt(tasks, expected):
    assert build_prompt(tasks) == expected
    assert validate_prompt(expected) == expected


def test_validate_prompt_rejects_free_text():
    with pytest.raises(ValueError):
        validate_prompt("Convert this page")
    with pytest.raises(ValueError):
        validate_prompt("<doclang> [<tables>]")
    assert validate_prompt("<doclang> [<ocr>,<layout>]") == "<doclang> [<ocr>, <layout>]"
