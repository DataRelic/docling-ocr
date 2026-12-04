# DocLang as emitted by the model

[DocLang](https://doclang.ai/) is the markup language Granite Docling V2 writes for a page: each
element's type, position and reading order, with the text, tables (OTSL) and formulas (LaTeX) inside it.
This file records what the DocLang parser in `src/doclingocr/doclang.py` handles. It was found by
inspecting the tokenizer's added vocabulary and real generations, not assumed. The model card
([2B](https://huggingface.co/ibm-granite/granite-docling-v2-2b),
[500M](https://huggingface.co/ibm-granite/granite-docling-v2-500m)) is the authoritative description of the format.

## Location tokens

Location tokens are single special tokens spelled `<location value="N"/>`. The vocabulary holds
`N = 0...1024`; outputs use the 0-512 grid of the model card, in the order `x0 y0 x1 y1` from the
top-left, each axis normalised independently to the page (a 1224x1584 page maps x by 1224/512 and y by
1584/512). They follow the element's opening tag (and its attribute tags).

## Attributes

Attributes are split: `<layer value="` and `<label value="` are special tokens, the value is ordinary
text tokens, and the closing `"/>` is an ordinary token. Combined special tokens exist:
`<picture><label value="`, `<code><label value="`, `<ldiv><marker>`, `</marker></ldiv>`.

## Seen in outputs

`<doclang>`, `<page_header>`, `<page_footer>`, `<layer value="furniture"/>`, `<heading level="2">`,
`<text>`, `<footnote>`, `<caption>`, `<picture><label value="icon|bar_chart|flow_chart|..."/>`,
`<description>` (with `[<detailed>]`), `<table>` with OTSL `<fcel/> <ecel/> <ched/> <lcel/> <ucel/> <nl/>`,
`<formula>` (block, or inline inside text and table cells), `<code><label value="Python"/>` + `<content>`,
`<list>` with items introduced by `<ldiv><marker>...</marker></ldiv>` or `<ldiv/>` (items are never
closed), `<![CDATA[ ... ]]>` (both markers are special tokens), `<|end_of_text|>`.

## Also in the vocabulary

`<title>`, `<section level="k">`, `<heading level="1...6">`, `<list ordered="true|false">`,
`<rhed/> <srow/> <corn/> <xcel/>`, `<otsl>`, `<floating_group class="...">`, `<group>`,
`<inline class="...">`, `<bold> <italic> <underline> <strikethrough> <subscript> <superscript>
<handwriting>`, `<checkbox ...>`, `<form>...`, `<field_region>`, `<field_item>`, `<key_value>`,
`<key> <value>`, `<chart>`, `<molecule>`, `<watermark>`, `<page_break/>`, `<br/>`, `<h_ref uri="`,
`<rtl>`, plus a block of plain CJK/Hangul text tokens that are added but not special. Unknown tags become
generic elements. Tags beyond what appeared in the 12 sample pages (forms, key/value, checkboxes, floating
groups) are handled generically and are not covered by test fixtures.

## Conversion to DoclingDocument

The merged DoclingDocument comes from docling-core itself: each page's DocLang is deserialized on its own
(`DocLangDocDeserializer().deserialize_str`, strict first, then with `repair_unescaped_text=True`) and the
pages are joined with `DoclingDocument.concatenate`. A page that failed or does not convert becomes an
empty page so numbering stays aligned.
