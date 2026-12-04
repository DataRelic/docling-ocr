# Library format (`schema_version: 1`)

The library is a folder with one subfolder per document. The CLI and the web app read and write the same
files. Every JSON file is written to a temp file and renamed into place, and `document.json` is rewritten
after every page.

```
library/<doc_id>/
  document.json          id, title, source {filename, sha256, kind, page_count, dpi, origin},
                         created/updated, model {id, alias, revision}, prompt, record_timeline,
                         status (queued|running|done|partial|failed|cancelled|interrupted), page_count
                         (selected), pages [{n, status (pending|done|failed), truncated, error, num_tokens,
                         seconds, num_elements, conversion_ok}], stats (aggregates), run {started, finished,
                         batch_size, wall_s, pid, host}, exports {built, files, merge, pages_missing, ...}
  source/<original file>
  pages/0001.png         page image (144 DPI for PDFs)
  pages/0001.json        page result: status, error, truncated, prompt, model, image {width, height, sha256},
                         generation {input_tokens, image_tiles, stop_reason, route, batch_size}, stats,
                         doclang (raw), elements (see below), parse warnings,
                         conversion {ok, repaired, error}, markdown, html
  pages/0001.trace.json  only with --record-timeline: {page, model, prompt, grid, tokens: {id, text,
                         special, ms, kind, el}} (columnar timeline, see below)
  exports/document.md    merged Markdown; `<!-- page N -->` before each page
  exports/document.html  merged HTML
  exports/document.json  merged DoclingDocument (bboxes in page-image pixels, original page numbers)
  exports/document.doclang   raw DocLang, pages joined with `<!-- page N -->` lines
  exports/tables/pNNNN-tK.csv   K-th table on page N (UTF-8 with BOM; spanning cells fill their top-left slot)
  exports/figures/pNNNN-fK.png  crop of the K-th picture's box from the page image
```

The library root is `--library DIR`, else `$DOCLINGOCR_HOME`, else `./library` in the current directory.
The web app also keeps upload staging in `<library>/.uploads/` and thumbnails in `<library>/.cache/`.
Each upload stages one file in a directory whose name records a hash of the server hostname, its PID, and a
random ID. The server removes the stage when the request finishes. At startup it also removes stages owned
by a stopped process on the same host. Stages owned by live processes or other hosts are preserved.
For older UUID-only stages, cleanup requires both the directory and any staged file to have been unchanged
for more than one hour. Startup logs successful cleanup and warns when a filesystem error prevents removal.

The default document id is a lowercase slug of the filename stem, up to 40 characters, followed by `-` and the
first eight hex digits of the source SHA-256. A stem with no ASCII letters or digits uses `doc`. A document left `running` by a process that was killed is
shown as `interrupted`; its pending pages stay pending and run again on resume.

## Elements and timeline

`pages/NNNN.trace.json` holds the token timeline, `pages/NNNN.json` the elements (excerpt):

```jsonc
{
  "tokens": {                                 // columnar timeline, index i = i-th generated token
    "id": [100326, ...], "text": ["<doclang>", ...], "special": [true, ...],
    "ms": [341.2, ...],                       // ms since generate() started (first includes prefill)
    "kind": ["tag", "loc", "text", "attr", "eos", ...],
    "el": [-1, 0, 0, ...]                     // innermost element owning the token (-1: none)
  },
  "elements": [{
    "id": 3, "type": "text", "attrs": {"layer": "furniture", "level": "2", "label": "..."},
    "parent": null, "children": [], "depth": 0,
    "bbox": [x0, y0, x1, y1],                 // 0-512 grid, or null without <layout>
    "bbox_norm": [0.17, 0.21, ...],           // bbox / 512
    "bbox_tok": 14,                           // index of the 4th location token
    "tok_start": 9, "tok_end": 60,            // [start, end) token range that produced it
    "closed": true,                           // false if closed implicitly / truncated
    "text": "plain text",
    "spans": [[tok, "text", ["b", "f#3"]], ...],// content with the token that produced it + marks
    "marker": "-",                            // list items
    "inline_formulas": {"f#3": [start, end]}, // inline LaTeX runs (text or table cells)
    "table": {"num_rows": 21, "num_cols": 13, "otsl": [["ecel","ched",...],...],
              "cells": [{"row":0,"col":1,"rowspan":1,"colspan":1,"kind":"ched","header":true,
                         "tok":20,"text":"N","spans":[...]}]}
  }],
  "parse": {"warnings": [], "root_attrs": {}, "stray_loc_tokens": []}
}
```

Pages without a recorded timeline have no model token list; for the DocLang view the server splits the
stored DocLang back into tag and text pieces and parses those (`doclang.pseudo_tokens`), which gives the
same elements, boxes and text.

Timestamps in the timeline are taken in the streamer callback, i.e. when Transformers hands over each
token; they include Python overhead but no network time.

## Ingest events

For embedding, `doclingocr.ingest.ingest(lib, paths, IngestOptions(...), on_event=..., cancel=...)` emits
`doc_started`, `model_loading`/`model_loaded`, `page_started`, `tokens`, `page_finished`, `exports_built`,
`doc_finished` (see the module docstring in `src/doclingocr/ingest.py`).
