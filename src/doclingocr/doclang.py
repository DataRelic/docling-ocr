"""Streaming, tolerant parser for Granite Docling V2 DocLang output.

Works on the *token* sequence (text + is_special flag), not on the decoded string: every DocLang
tag and location is a single special token, while text, attribute values and the `"/>` that ends
an attribute are ordinary tokens. Parsing tokens avoids confusing `<` inside text/LaTeX/code with
markup, and gives every element the exact token range that produced it.

Observed vocabulary (granite-docling-v2-2b tokenizer + real generations):
  location      <location value="N"/>          N = 0..1024 in the vocab, 0..512 grid in practice
  root          <doclang> ... </doclang>
  blocks        <text> <heading level="k"> <title> <page_header> <page_footer> <footnote>
                <picture> <caption> <description> <table> <formula> <code> <list> ...
  attributes    <layer value="furniture"/>  <label value="bar_chart"/>  (value text is ordinary
                tokens, closed by an ordinary `"/>` token); combined tokens such as
                `<picture><label value="` and `<code><label value="`
  list items    <ldiv><marker>•</marker></ldiv> or <ldiv/>, items are *not* closed
  tables        OTSL: <fcel/> <ecel/> <ched/> <rhed/> <srow/> <corn/> <lcel/> <ucel/> <xcel/> <nl/>
  inline        <formula> inside text (LaTeX), <bold> <italic> <underline> <strikethrough>
                <subscript> <superscript> <handwriting> ...
  CDATA         <![CDATA[ ... ]]> (both markers are special tokens)

Usage:
    p = DocLangParser()
    for text, special in tokens: p.feed(text, special)
    p.finish();  p.elements_json()
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable

GRID = 512

LOC_RE = re.compile(r'^<location value="(\d+)"/>$')
TAG_RE = re.compile(r"<[^<>]*>")
NAME_RE = re.compile(r"^<\s*/?\s*([A-Za-z_][\w:.\-]*)")
ATTR_RE = re.compile(r'([A-Za-z_][\w:.\-]*)="([^"]*)"')
ATTR_CLOSE_RE = re.compile(r'"\s*(/?)>')

EOS_TOKENS = {"<|end_of_text|>", "<|endoftext|>", "<end_of_utterance>"}
OTSL = {"fcel", "ecel", "ched", "rhed", "srow", "corn", "lcel", "ucel", "xcel", "nl"}
OTSL_ANCHORS = {"fcel", "ecel", "ched", "rhed", "srow", "corn"}
INLINE_MARKS = {
    "bold": "b", "italic": "i", "underline": "u", "strikethrough": "s",
    "subscript": "sub", "superscript": "sup", "handwriting": "hw", "rtl": "rtl",
    "h_ref": "a", "inline": "inline", "marker": "marker", "uri": "uri", "hint": "hint",
}
# Element types that may directly contain *block* formulas (anywhere else a formula is inline).
BLOCK_PARENTS = {None, "picture", "floating_group", "group", "section", "field_region", "form",
                 "chart", "key_value", "list", "index", "form_item", "field_item", "molecule"}
TRANSPARENT = {"content", "otsl", "tabular", "doclang"}
IGNORED_SELF_CLOSING = {"page_break", "time_break"}
ENTITIES = {"&amp;": "&", "&lt;": "<", "&gt;": ">", "&quot;": '"', "&apos;": "'"}
ENTITY_RE = re.compile(r"&(amp|lt|gt|quot|apos);")


def unescape(s: str) -> str:
    return ENTITY_RE.sub(lambda m: ENTITIES[m.group(0)], s) if "&" in s else s


@dataclass
class Frame:
    kind: str          # "el" | "inline" | "transparent" | "ldiv"
    name: str
    el: int | None = None
    mark: str | None = None


@dataclass
class Element:
    id: int
    type: str
    attrs: dict[str, str]
    parent: int | None
    depth: int
    tok_start: int
    tok_end: int | None = None
    closed: bool = False
    locs: list[int] = field(default_factory=list)
    loc_toks: list[int] = field(default_factory=list)
    extra_locs: list[int] = field(default_factory=list)
    children: list[int] = field(default_factory=list)
    spans: list[list[Any]] = field(default_factory=list)   # [tok, text, marks:list[str]]
    marker: str = ""
    inline_formulas: dict[str, list[int | None]] = field(default_factory=dict)  # mark -> [start, end)
    table: dict[str, Any] | None = None

    @property
    def bbox(self) -> list[int] | None:
        return self.locs[:4] if len(self.locs) >= 4 else None


class DocLangParser:
    def __init__(self) -> None:
        self.elements: list[Element] = []
        self.stack: list[Frame] = []
        self.n = 0                     # tokens consumed
        self.kinds: list[str] = []     # per token: tag | loc | text | attr | eos
        self.token_el: list[int] = []  # per token: owning element id (-1 = none)
        self.in_cdata = False
        self.attr_buf: str | None = None
        self.attr_start = 0
        self.attr_value_from = 0
        self.done = False
        self.root_attrs: dict[str, str] = {}
        self.stray_locs: list[int] = []
        self.warnings: list[str] = []
        self.dirty: set[int] = set()
        self._formula_seq = 0
        self._last_el: int | None = None

    # ------------------------------------------------------------------ helpers
    def _innermost_el(self) -> Element | None:
        for f in reversed(self.stack):
            if f.kind == "el":
                return self.elements[f.el]
        return None

    def _marks(self) -> list[str]:
        """Inline marks active above the innermost element frame."""
        out: list[str] = []
        for f in reversed(self.stack):
            if f.kind == "el":
                break
            if f.kind == "inline" and f.mark:
                out.append(f.mark)
            elif f.kind == "ldiv":
                out.append("marker")
        out.reverse()
        return list(dict.fromkeys(out))

    def _new_el(self, type_: str, attrs: dict[str, str], tok: int) -> Element:
        parent = self._innermost_el()
        el = Element(id=len(self.elements), type=type_, attrs=dict(attrs),
                     parent=parent.id if parent else None,
                     depth=(parent.depth + 1) if parent else 0, tok_start=tok)
        self.elements.append(el)
        if parent:
            parent.children.append(el.id)
            self.dirty.add(parent.id)
        self.stack.append(Frame("el", type_, el=el.id))
        self.dirty.add(el.id)
        self._last_el = el.id
        return el

    def _pop_to(self, idx: int, end_tok: int, closed_tok: int | None) -> None:
        """Pop frames stack[idx:]; the frame at idx closes at closed_tok (explicit close),
        frames above it are closed implicitly at end_tok."""
        while len(self.stack) > idx:
            f = self.stack.pop()
            explicit = len(self.stack) == idx and closed_tok is not None
            if f.kind == "el":
                el = self.elements[f.el]
                el.tok_end = (closed_tok + 1) if explicit else end_tok
                el.closed = explicit
                self.dirty.add(el.id)
                self._last_el = el.id
            elif f.mark and f.mark.startswith("f#"):
                owner = self._innermost_el()
                if owner and f.mark in owner.inline_formulas:
                    owner.inline_formulas[f.mark][1] = (closed_tok + 1) if explicit else end_tok
                    self.dirty.add(owner.id)

    def _close_implicit_text(self, tok: int) -> None:
        if len(self.stack) == 1 and self.stack[0].kind == "el" and \
                self.elements[self.stack[0].el].attrs.get("implicit") == "true":
            self._pop_to(0, tok, None)

    def _table_ctx(self) -> tuple[int, Element] | None:
        """(stack index, element) of the innermost table, if no other element sits above it."""
        for k in range(len(self.stack) - 1, -1, -1):
            f = self.stack[k]
            if f.kind == "el":
                el = self.elements[f.el]
                return (k, el) if el.type == "table" else None
        return None

    # ------------------------------------------------------------------ feeding
    def feed(self, text: str, special: bool) -> int:
        """Consume one token; returns its index."""
        i = self.n
        self.n += 1
        self.kinds.append("text")
        self.token_el.append(-1)
        self._last_el = None

        if self.attr_buf is not None:
            if special:
                self._finish_attr(i, force=True)
            else:
                self.kinds[i] = "attr"
                self.attr_buf += text
                self._try_close_attr(i)
                self._set_token_el(i)
                return i

        if special:
            self._feed_special(text, i)
        else:
            self._handle_text(text, i)
        self._set_token_el(i)
        return i

    def _set_token_el(self, i: int) -> None:
        if self._last_el is not None:
            self.token_el[i] = self._last_el
        else:
            el = self._innermost_el()
            self.token_el[i] = el.id if el else -1

    def _feed_special(self, text: str, i: int) -> None:
        m = LOC_RE.match(text)
        if m:
            self.kinds[i] = "loc"
            self._handle_loc(int(m.group(1)), i)
            return
        self.kinds[i] = "tag"
        if text in EOS_TOKENS:
            self.kinds[i] = "eos"
            return
        if self.done:
            return
        if text == "<![CDATA[":
            self.in_cdata = True
            return
        if text == "]]>":
            self.in_cdata = False
            return
        if self.in_cdata:
            # Inside CDATA, special tokens are literal text unless they close an open element
            # (tolerates a model that forgets "]]>").
            names = [NAME_RE.match(t).group(1) for t in TAG_RE.findall(text) if t.startswith("</") and NAME_RE.match(t)]
            if names and any(f.name == names[0] for f in self.stack):
                self.in_cdata = False
            else:
                self.kinds[i] = "text"
                self._handle_text(text, i, literal=True)
                return
        if text.endswith('="'):
            self.attr_buf = text
            self.attr_start = i
            self.attr_value_from = len(text)
            return
        self._handle_tags(text, i, i)

    def _try_close_attr(self, i: int) -> None:
        buf = self.attr_buf
        # the value starts right after the opening special token (which ends with '="')
        m = ATTR_CLOSE_RE.search(buf, self.attr_value_from)
        if not m:
            return
        tagstr, rest = buf[: m.end()], buf[m.end():]
        self.attr_buf = None
        self._handle_tags(tagstr, self.attr_start, i)
        if rest:
            self._handle_text(rest, i)

    def _finish_attr(self, i: int, force: bool) -> None:
        buf = self.attr_buf or ""
        self.attr_buf = None
        self.warnings.append(f"unterminated attribute at token {self.attr_start}: {buf[:60]!r}")
        self._handle_tags(buf + '"/>', self.attr_start, i - 1)

    def _handle_tags(self, s: str, start: int, end: int) -> None:
        for m in TAG_RE.finditer(s):
            self._handle_tag(m.group(0), start, end)

    def _handle_tag(self, tag: str, start: int, end: int) -> None:
        nm = NAME_RE.match(tag)
        if not nm:
            self.warnings.append(f"unparsable tag {tag!r} at token {start}")
            return
        name = nm.group(1)
        attrs = dict(ATTR_RE.findall(tag))
        if tag.startswith("</"):
            self._close_tag(name, start, end)
        elif tag.endswith("/>"):
            self._self_closing(name, attrs, tag, start, end)
        else:
            self._open_tag(name, attrs, start, end)

    def _open_tag(self, name: str, attrs: dict[str, str], start: int, end: int) -> None:
        if name == "doclang":
            self.root_attrs.update(attrs)
            return
        if name not in INLINE_MARKS:
            self._close_implicit_text(start)
        if name == "ldiv":
            self._new_list_item(start)
            self.stack.append(Frame("ldiv", "ldiv"))
            return
        if name in TRANSPARENT:
            self.stack.append(Frame("transparent", name))
            return
        tctx = self._table_ctx()
        if tctx and name not in ("caption", "footnote", "table"):
            # rich content inside a table cell (<text>, <formula>, bold...) -> inline
            mark = INLINE_MARKS.get(name, name)
            if name == "formula":
                self._formula_seq += 1
                mark = f"f#{self._formula_seq}"
                tctx[1].inline_formulas[mark] = [start, None]
                self.dirty.add(tctx[1].id)
            self.stack.append(Frame("inline", name, mark=mark))
            return
        if name in INLINE_MARKS:
            self.stack.append(Frame("inline", name, mark=INLINE_MARKS[name]))
            return
        if name == "formula":
            parent = self._innermost_el()
            if parent is not None and parent.type not in BLOCK_PARENTS:
                self._formula_seq += 1
                mark = f"f#{self._formula_seq}"
                parent.inline_formulas[mark] = [start, None]
                self.dirty.add(parent.id)
                self.stack.append(Frame("inline", name, mark=mark))
                return
        el = self._new_el(name, attrs, start)
        if name == "table":
            el.table = {"rows": [], "cur": []}

    def _new_list_item(self, tok: int) -> None:
        # close a previous item (items are not explicitly closed) and anything opened inside it
        for k in range(len(self.stack) - 1, -1, -1):
            f = self.stack[k]
            if f.kind == "el" and self.elements[f.el].type == "list_item":
                self._pop_to(k, tok, None)
                break
            if f.kind == "el" and self.elements[f.el].type == "list":
                self._pop_to(k + 1, tok, None)
                break
        self._new_el("list_item", {}, tok)

    def _close_tag(self, name: str, start: int, end: int) -> None:
        if name == "doclang":
            if self.stack:
                self._pop_to(0, start, None)
            self.done = True
            return
        if name == "list":
            # implicit close of the open item, explicit close of the list
            for k in range(len(self.stack) - 1, -1, -1):
                f = self.stack[k]
                if f.kind == "el" and f.name == "list":
                    self._pop_to(k, start, end)
                    return
        for k in range(len(self.stack) - 1, -1, -1):
            if self.stack[k].name == name:
                self._pop_to(k, start, end)
                return
        self.warnings.append(f"unmatched </{name}> at token {start}")

    def _self_closing(self, name: str, attrs: dict[str, str], tag: str, start: int, end: int) -> None:
        if name == "location":
            v = attrs.get("value")
            if v is not None and v.isdigit():
                self._handle_loc(int(v), start)
            return
        if name in OTSL:
            tctx = self._table_ctx()
            if tctx is None:
                self.warnings.append(f"OTSL <{name}/> outside a table at token {start}")
                return
            k, tbl = tctx
            # close inline frames left open inside the previous cell
            self._pop_to(k + 1, start, None)
            t = tbl.table
            if name == "nl":
                t["rows"].append(t["cur"])
                t["cur"] = []
            else:
                t["cur"].append({"kind": name, "tok": start, "spans": []})
            self.dirty.add(tbl.id)
            self._last_el = tbl.id
            return
        if name == "ldiv":
            self._new_list_item(start)
            return
        if name == "br":
            self._handle_text("\n", start, literal=True)
            return
        if name == "checkbox":
            on = attrs.get("class") == "selected" or attrs.get("selected") == "true"
            self._handle_text("[x] " if on else "[ ] ", start, literal=True)
            return
        if name in IGNORED_SELF_CLOSING:
            return
        el = self._innermost_el()
        if el is None:
            self.root_attrs.update({name: attrs.get("value", "")} if attrs else {name: ""})
            return
        if "value" in attrs and len(attrs) == 1:
            el.attrs[name] = attrs["value"]
        elif attrs:
            for k, v in attrs.items():
                el.attrs[f"{name}.{k}"] = v
        else:
            el.attrs[name] = "true"
        self.dirty.add(el.id)

    def _handle_loc(self, v: int, i: int) -> None:
        el = self._innermost_el()
        if el is None:
            self.stray_locs.append(i)
            return
        if el.table is not None and el.bbox is not None and (el.table["cur"] or el.table["rows"]):
            cells = el.table["cur"]
            if cells:
                cells[-1].setdefault("locs", []).append(v)
            self._last_el = el.id
            return
        if len(el.locs) < 4:
            el.locs.append(v)
            el.loc_toks.append(i)
        else:
            el.extra_locs.append(v)
        self.dirty.add(el.id)
        self._last_el = el.id

    def _handle_text(self, text: str, i: int, literal: bool = False) -> None:
        if self.done or not text:
            return
        if not (literal or self.in_cdata):
            text = unescape(text)
        el = self._innermost_el()
        if el is None:
            if not text.strip():
                return
            el = self._new_el("text", {"implicit": "true"}, i)
        marks = self._marks()
        if el.table is not None:
            t = el.table
            cell = t["cur"][-1] if t["cur"] else None
            if cell is not None:
                cell["spans"].append([i, text, marks])
                self.dirty.add(el.id)
                self._last_el = el.id
                return
        el.spans.append([i, text, marks])
        if "marker" in marks:
            el.marker += text
        self.dirty.add(el.id)
        self._last_el = el.id

    def finish(self) -> None:
        if self.attr_buf is not None:
            self._finish_attr(self.n, force=True)
        if self.stack:
            self.warnings.append("output ended with unclosed elements: " +
                                 ", ".join(f.name for f in self.stack if f.kind == "el"))
            self._pop_to(0, self.n, None)
        if not self.done:
            self.warnings.append("missing </doclang> (truncated output?)")

    # ------------------------------------------------------------------ output
    def element_json(self, el: Element) -> dict[str, Any]:
        bbox = el.bbox
        d: dict[str, Any] = {
            "id": el.id,
            "type": el.type,
            "attrs": el.attrs,
            "parent": el.parent,
            "children": el.children,
            "depth": el.depth,
            "bbox": bbox,
            "bbox_norm": [round(min(max(v / GRID, 0.0), 1.0), 5) for v in bbox] if bbox else None,
            "bbox_tok": el.loc_toks[3] if bbox else None,
            "tok_start": el.tok_start,
            "tok_end": el.tok_end,
            "closed": el.closed,
            "text": "".join(s[1] for s in el.spans if "marker" not in s[2]).strip(),
            "spans": el.spans,
        }
        if el.marker:
            d["marker"] = el.marker.strip()
        if el.inline_formulas:
            d["inline_formulas"] = el.inline_formulas
        if el.extra_locs:
            d["extra_locs"] = el.extra_locs
        if el.table is not None:
            d["table"] = table_structure(el.table)
            d["text"] = "\n".join(
                " | ".join("".join(s[1] for s in c["spans"]).strip() for c in row)
                for row in _rows(el.table))
        return d

    def elements_json(self) -> list[dict[str, Any]]:
        return [self.element_json(e) for e in self.elements]

    def take_dirty(self) -> list[dict[str, Any]]:
        ids = sorted(self.dirty)
        self.dirty.clear()
        return [self.element_json(self.elements[k]) for k in ids]


def _rows(t: dict[str, Any]) -> list[list[dict[str, Any]]]:
    rows = list(t["rows"])
    if t["cur"]:
        rows.append(t["cur"])
    return rows


def table_structure(t: dict[str, Any]) -> dict[str, Any]:
    """Resolve OTSL rows into anchor cells with row/col spans."""
    rows = _rows(t)
    ncols = max((len(r) for r in rows), default=0)
    grid = [[(r[c]["kind"] if c < len(r) else None) for c in range(ncols)] for r in rows]
    cells = []
    for ri, r in enumerate(rows):
        for ci, cell in enumerate(r):
            if cell["kind"] not in OTSL_ANCHORS:
                continue
            cs = 1
            while ci + cs < ncols and grid[ri][ci + cs] in ("lcel", "xcel"):
                cs += 1
            rs = 1
            while ri + rs < len(rows) and grid[ri + rs][ci] in ("ucel", "xcel"):
                rs += 1
            out = {"row": ri, "col": ci, "rowspan": rs, "colspan": cs, "kind": cell["kind"],
                   "header": cell["kind"] in ("ched", "rhed", "corn"), "tok": cell["tok"],
                   "text": "".join(s[1] for s in cell["spans"]).strip(), "spans": cell["spans"]}
            if cell.get("locs"):
                out["locs"] = cell["locs"]
            cells.append(out)
    return {"num_rows": len(rows), "num_cols": ncols,
            "otsl": [[c["kind"] for c in r] for r in rows], "cells": cells}


def parse_tokens(tokens: Iterable[tuple[str, bool]]) -> DocLangParser:
    p = DocLangParser()
    for text, special in tokens:
        p.feed(text, special)
    p.finish()
    return p


PSEUDO_SPECIAL_RE = re.compile(r"<!\[CDATA\[|\]\]>|<[^<>]*>")


def pseudo_tokens(doclang: str) -> list[tuple[str, bool]]:
    """Split stored DocLang text back into (text, special) pieces for the parser when the real
    token sequence was not kept: every tag / location is one special piece, text runs are ordinary
    pieces. Inside CDATA the parser itself turns tag-like pieces back into literal text (as it does
    for model tokens). Element types, boxes and text match the token-level parse; token indices
    refer to these pieces instead of model tokens."""
    out: list[tuple[str, bool]] = []
    pos = 0
    for m in PSEUDO_SPECIAL_RE.finditer(doclang):
        if m.start() > pos:
            out.append((doclang[pos:m.start()], False))
        out.append((m.group(0), True))
        pos = m.end()
    if pos < len(doclang):
        out.append((doclang[pos:], False))
    return out
