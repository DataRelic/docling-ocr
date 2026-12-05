<img src="assets/icon.svg" width="64" height="64" alt="">

# Docling OCR

A local ingest centre for IBM's [Granite Docling V2](https://huggingface.co/ibm-granite/granite-docling-v2-2b)
models. Drop in PDFs or images, every page is run through the model on your own NVIDIA GPU, and you browse the
result next to the source page, with boxes on the page linked to the extracted output. The result is saved in a
local library and can be exported as Markdown, HTML, Docling JSON, DocLang, table CSVs and figure crops. OCR runs
locally. The app stores your documents and results in your library. See [Where your data goes](#where-your-data-goes)
for model downloads and the optional online formula renderer.

![A page of NIST AI 100-1 next to its extracted output, with the export panel open](docs/images/document.png)

*A page of NIST AI 100-1 (public domain): page image with boxes on the left, extracted output in the middle,
export panel on the right.*

This is an independent project. It is not affiliated with, sponsored by or endorsed by IBM or the Docling project.

## Quick start

Docling OCR is developed and tested end to end on Windows 11 with an RTX 4090. You need an NVIDIA GPU, Git and
uv (it uses Python 3.12, which uv can install); see [Requirements](#requirements) for detail.

**Check your driver first.** `uv sync` installs the CUDA 13.2 build of PyTorch, which needs a driver that supports
CUDA 13.2. If yours is older, read [Requirements](#requirements) before installing; it may save you a
multi-gigabyte download.

There are two models. The VRAM figures are for batch size 1, measured on the RTX 4090:

| Model | VRAM to plan for | Download |
| --- | --- | --- |
| Granite Docling V2 2B (default) | about 6-7 GiB | about 5 GB |
| Granite Docling V2 500M | about 2-3 GiB | about 1 GB |

The 2B is the default; choose the 500M in the Ingest screen or with `--model 500m`.

Install:

```bash
git clone https://github.com/DataRelic/docling-ocr
cd docling-ocr
uv sync
```

Check that torch can see your GPU before you start processing:

```bash
uv run python -c "import torch; print(torch.cuda.is_available())"    # should print True
```

Then start the app:

```bash
uv run docling-ocr serve
```

Open http://127.0.0.1:8642 and drop a PDF onto the window. The first job downloads the model (about 5 GB for
the 2B) and loads it; later runs load it from the Hugging Face cache in a few seconds.

**Local access only.** The server listens on `127.0.0.1:8642` and has no authentication. With `--host 0.0.0.0`,
anyone who can reach the port can view and export library documents, submit GPU jobs and delete documents. Keep
the default address for personal use.

### Windows troubleshooting

If uv reports that `docling-ocr.exe` is in use, stop the running server before updating or syncing the
environment. To run another command against the already-synced environment, use
`uv run --no-sync docling-ocr list`. If Hugging Face warns that symlinks are unavailable, downloads still work but
cached revisions can use extra disk space. Enable Windows Developer Mode to allow symlinks.

## What it does

- **Ingest PDFs and images.** PDF pages are rendered at 144 DPI; an image is one page. A whole folder can be
  ingested at once; each file becomes one document.
- **Live view while processing.** The page being generated fills in token by token: boxes appear on the page
  image as each element is located, with the rendered output and the DocLang tokens next to it. At batch sizes
  above 1 every page of the batch is live; click one in the page rail to watch it. The page rail and library
  update as pages finish.
- **Side-by-side review.** The page image with type-coloured boxes next to the output as Rendered, Markdown or
  DocLang. Hover or click a box, block or token and the other side follows.
- **Exports.** Markdown, HTML, Docling JSON (DoclingDocument), raw DocLang, one CSV per table, one PNG per
  figure, or everything as a zip. Exports are saved in the document's folder and rebuilt without the GPU.
- **Resume, cancel, retry.** Finished pages are saved as they complete. A stopped or killed run picks up where it
  left off; failed pages can be retried; a single page, or the whole document with the other model, can be re-run.
- **Two models.** Granite Docling V2 2B (default) and 500M, which is lighter and uses about a third of the VRAM.
- **Optional replay.** Record a per-token timeline for a page and replay how it was extracted, element by element.
- **CLI and web app.** Both work on the same library folder.
- **Local only.** See [Privacy](#where-your-data-goes).

## Requirements

- An NVIDIA GPU with a recent driver. From the benchmark (RTX 4090, `torch.cuda.max_memory_allocated`), generation
  peaks at 5.6 GiB of VRAM for the 2B model and 1.6 GiB for the 500M at batch size 1; the CUDA context adds roughly
  0.5-1 GiB, so plan for about 6-7 GiB and about 2-3 GiB. Larger batch sizes need more (2B: 9.8 GiB at batch 4,
  15 GiB at batch 8). Smaller GPUs have not been tried.
- GPU OCR has been tested only on Windows 11. On Linux, lint and the test suite pass in CI with a fake engine,
  but GPU OCR has not been run there. macOS is not supported (the setup targets CUDA).
- [Git](https://git-scm.com/) and [uv](https://docs.astral.sh/uv/). Python 3.12 is the only supported version;
  uv can install it if you do not have it.
- Disk space for the Python environment and package cache (`uv sync` installs the CUDA build of PyTorch, which is
  large), the model weights downloaded from Hugging Face on first use (about 5 GB for the 2B model and about 1 GB
  more for the 500M), and your library, which stores a copy of each input, the rendered pages and the exports.
- The pinned PyTorch is the CUDA 13.2 build (`cu132` index in `pyproject.toml`), which needs a driver that
  supports CUDA 13.2; it was developed with a driver reporting CUDA 13.3. For an older driver, change the index in
  `pyproject.toml` to one your driver supports (for example `cu126` or `cu130`) and pin a torch version that
  index carries. This has not been tried.

## Using the web app

`uv run docling-ocr serve` starts the app on `127.0.0.1:8642` over the library folder (see
[Where your data goes](#where-your-data-goes)). It has three screens.

### Library

![The Library screen with document cards](docs/images/library.png)

*The documents shown are public domain or openly licensed; see [NOTICE](NOTICE) for sources.*

Every document with its first page, status and live progress. Search, filter by status, delete. You can drop
files anywhere in the window to ingest them.

### Ingest

![The Ingest screen with the model, task and batch options](docs/images/ingest.png)

Add PDFs or images and choose:

- the model (2B or 500M);
- what to extract: the full page, or a combination of tasks such as `<doclang> [<ocr>, <layout>]`;
- a PDF page range such as `1-5, 9`;
- the batch size (see [Known limitations](#known-limitations));
- whether to record the replay timeline (forces batch size 1).

Each file becomes a job. Jobs run one at a time on one GPU worker; the model loads with the first job, and
choosing the other model unloads the first. The queue shows pages done, the current page, tokens per second and
an estimate, with a cancel button.

### Document

![A page with a dense list: boxes on the page, output on the right](docs/images/document-boxes.png)

A page rail with per-page status, the page with boxes, and the output as **Rendered**, **Markdown** (from
docling-core) or **DocLang** (the model's token stream). Hovering or clicking a box, block or token highlights
the matching item on the other side. Keys: left/right arrow (or `j`/`k`, PageUp/PageDown) for the previous or next page.

The **Export** panel downloads each format or everything as a zip, copies the Markdown, shows the exports folder
and lists the page's tables and figures. Under "Run again" it re-runs pending pages, failed pages, one page, or
the whole document with the other model.

A page processed with the replay timeline recorded gets a **Replay** tab: play and pause with Space, step
between elements with the arrow keys. Pages without a recording do not show the tab.

![The Replay tab in the dark theme, stepping through page 1 of a BLS news release](docs/images/replay.webp)

*Replay of page 1 of the BLS news release "The Employment Situation" (public domain): boxes appear on the page as
each element is replayed, with the token timeline at the bottom.*

The Document screen in the dark theme (the app follows the system setting):

![The Document screen in the dark theme](docs/images/document-dark.png)

If the server is killed while a document is running, that document is shown as `interrupted` after the next
start; use *Run pending pages* (or the same CLI command) to continue it.

## CLI reference

All commands except `bench` accept `--library DIR` (default: `$DOCLINGOCR_HOME`, else `./library`). `bench` reads
the demo data and writes its reports to `--out` and the corresponding `.json` file. Run
`uv run docling-ocr <command> --help` for the full text.

| Command | What it does |
| --- | --- |
| `docling-ocr ingest [paths ...]` | Process PDFs/images (files or folders) into the library |
| `docling-ocr list` | List documents |
| `docling-ocr show DOC` | Show one document; `--json` prints its `document.json` |
| `docling-ocr export DOC` | Rebuild the exports (no GPU); `--format md,html,json,doclang,tables,figures` (default all); `--out DIR` copies them to a folder |
| `docling-ocr delete DOC` | Delete a document and its files; asks first, `--yes` skips the question |
| `docling-ocr bench` | Benchmark 2B vs 500M on a fixed page set and write `docs/benchmarks.md` and `.json` |
| `docling-ocr serve` | Start the web app: `--host` (default `127.0.0.1`), `--port` (default 8642), `--preload` loads the configured model at startup (default `2b`), `--log-level` controls terminal logging (default `INFO`) |

Both `docling-ocr serve` and `python -m doclingocr.serve` accept `--log-level DEBUG` to show routine
asset and polling requests, inline export previews, and model-loading progress bars. At `INFO`, the
server logs job, model and page progress, export downloads, failed requests, and each event-stream
connection to stdout.

`DOC` is a document id, a unique id prefix, or an exact title.

Flags of `ingest`:

| Flag | Meaning |
| --- | --- |
| `--model MODEL` | `2b`, `500m`, or a Hugging Face model id (default: `2b`, or `$DOCLINGOCR_MODEL`). The two built-in models load a pinned commit; any other id follows its `main` unless `DOCLINGOCR_REVISION` is set |
| `--prompt PROMPT` | DocLang prompt, e.g. `'<doclang> [<ocr>, <layout>]'` (default `<doclang>`) |
| `--pages PAGES` | page selection for PDFs, e.g. `1-5,9` (default all) |
| `--batch-size N` | pages per `generate` call (default 1). Higher is faster and uses more VRAM. Output can differ from batch size 1. Source-text fidelity was comparable across batch sizes on the evaluated pages (see [Known limitations](#known-limitations)) |
| `--record-timeline` | store the per-token timeline (forces batch size 1) |
| `--force` | redo every selected page |
| `--retry-failed` | also rerun pages that failed |
| `--title TITLE`, `--id ID` | document title / id (single input only; default id is a lowercase slug of the filename stem, up to 40 characters, followed by `-` and the first eight hex digits of the source SHA-256; a stem with no ASCII letters or digits uses `doc`) |
| `--no-exports` | skip building exports at the end |
| `--samples` | also ingest the 12 sample pages (see [Demo data](#demo-data)) |

Examples:

```bash
uv run docling-ocr ingest report.pdf                       # all pages, 2B model
uv run docling-ocr ingest report.pdf --pages 1-5,9 --model 500m
uv run docling-ocr ingest scans/                           # every PDF/image in the folder
uv run docling-ocr list
uv run docling-ocr show report
uv run docling-ocr export report --out ./report-exports --format md,tables,figures
uv run docling-ocr delete report
```

Repeating an ingest processes pending pages. Add `--retry-failed` to include failed pages, or `--force` to redo the
selected pages. Ctrl+C or a killed process
loses at most the pages in flight. A different `--model` or `--prompt` than the document was made with needs
`--force`. A page that raises an error (for example out of memory) is marked `failed` and the run continues; a page
that stops at the 16384-token limit is kept and flagged `truncated`.

### Environment variables

| Variable | Meaning |
| --- | --- |
| `DOCLINGOCR_HOME` | Library folder. Order of precedence: `--library`, then `$DOCLINGOCR_HOME`, then `./library` |
| `DOCLINGOCR_MODEL` | Default model for the CLI, the API, the web form and `serve --preload`: `2b`, `500m` or a Hugging Face model id. An explicit `--model`, API field or form selection wins |
| `DOCLINGOCR_REVISION` | Overrides the pinned model commit, or sets the revision for a custom Hugging Face id |
| `DOCLINGOCR_DATA` | Directory containing `raw/` and `samples/` (default: `data/` in the checkout). Used by the sample fetcher and the benchmark |

## Where your data goes

The library is a folder, `./library` in the directory you run the command from unless you pass `--library DIR`
or set `DOCLINGOCR_HOME`. It is ignored by git. Per document:

```
library/<doc_id>/
  document.json        status, model, prompt, per-page status and stats
  source/              a copy of the original file
  pages/0001.png       page image
  pages/0001.json      page result: raw DocLang, elements with boxes, Markdown, HTML
  pages/0001.trace.json  only with the replay timeline
  exports/             document.md, document.html, document.json, document.doclang,
                       tables/*.csv, figures/*.png
```

The web app also keeps upload staging in `<library>/.uploads/` and thumbnails in `<library>/.cache/`. The full
format is in [docs/library-format.md](docs/library-format.md). Model weights are in the Hugging Face cache
(`~/.cache/huggingface` by default), not in the library.

The built-in models use the revisions recorded in the benchmark, so an update to the model repository neither
changes results nor triggers a new download. Set `DOCLINGOCR_REVISION` to select another commit or branch. When
comparing revisions, use a new library or document ID: resuming an existing document can retain pages generated
with its previous revision.

**Privacy.** The code makes no network requests of its own except:

- the model download from Hugging Face on first use (via `huggingface_hub`/`transformers`; set
  `HF_HUB_OFFLINE=1` afterwards to forbid any further contact);
- `scripts/fetch_samples.py`, which you run yourself;
- the web page, which loads the KaTeX stylesheet and script from cdnjs.cloudflare.com in your browser to typeset
  formulas. No document content is sent. Offline, formulas are shown as LaTeX source.

There is no telemetry or analytics in this repository's code; the dependencies were not audited. The server
binds to `127.0.0.1` unless you pass `--host`; see the note on local access under [Quick start](#quick-start).
`document.json` records the machine's host name and process id of the run (used to detect interrupted runs); keep
that in mind before sharing a library folder.

## Models and performance

Measured on one RTX 4090 (Windows 11, torch 2.15.0+cu132), 24 pages: the first 12 pages of NIST AI 100-1 plus
the 12 sample pages, prompt `<doclang>`, greedy decoding, bfloat16, plain Transformers `generate` (no vLLM, no
speculative decoding).

| model | batch | pages/s | tokens/s | peak VRAM (GiB) | load time (s) |
| --- | ---: | ---: | ---: | ---: | ---: |
| 2B | 1 | 0.070 | 59 | 5.56 | 5.2 |
| 2B | 4 | 0.118 | 98 | 9.82 | 5.2 |
| 2B | 8 | 0.121 | 104 | 15.01 | 5.2 |
| 500M | 1 | 0.062 | 52 | 1.56 | 2.5 |
| 500M | 4 | 0.126 | 104 | 2.11 | 2.5 |
| 500M | 8 | 0.161 | 135 | 2.11 | 2.5 |

Page time is dominated by how much text a page holds: the median page took about 10-12 s at batch size 1, the
slowest 68-75 s. The 500M uses the density router from its model card (one extra
vision-encoder pass per page). Peak VRAM is the allocator peak; the process uses somewhat more.

**Agreement is not accuracy.** The benchmark also compares the 500M's output with the 2B's: mean text similarity
0.93, median 0.995, minimum 0.63. That measures how often the two models agree, not which one is right; no ground
truth was used. The two agree almost exactly on plain text pages and differ most on busy ones (charts, forms,
a two-column paper with a picture, a newspaper). If accuracy matters for your documents, check some pages by eye.

Full tables, the batch-drift comparison and the per-page list: [docs/benchmarks.md](docs/benchmarks.md)
(raw numbers in [docs/benchmarks.json](docs/benchmarks.json)). The published table is reproduced with
`uv run docling-ocr bench --batch-sizes 1,4,8` after fetching the [demo data](#demo-data). The command writes its
report into `docs/` by default; use `--out` to write elsewhere.

## Prompts and DocLang

The default prompt `<doclang>` converts the whole page. A task prompt asks for part of it: write
`<doclang> [<task>, ...]` with tasks from `<ocr>`, `<table>`, `<formula>`, `<picture>`, `<code>`, `<layout>` and
`<detailed>`, for example `<doclang> [<ocr>, <layout>]` for text with boxes. The exact spacing matters; the app
normalises it. See the model cards ([2B](https://huggingface.co/ibm-granite/granite-docling-v2-2b),
[500M](https://huggingface.co/ibm-granite/granite-docling-v2-500m)) for what each task returns. The model is not
instruction-following: it only understands these prompts.

DocLang ([doclang.ai](https://doclang.ai/)) is the markup the model writes: each element's type, its box
(location tokens on a 0-512 grid), reading order, text, tables and LaTeX formulas. The app parses it itself for the
live view and boxes, and uses docling-core to convert it to DoclingDocument, Markdown and HTML. What the parser
handles is listed in [docs/doclang.md](docs/doclang.md).

## Demo data

```bash
uv run python scripts/fetch_samples.py     # add --force to re-download and re-render
uv run docling-ocr ingest --samples        # the 12 sample pages, one document each
uv run docling-ocr ingest data/raw/nist/NIST.AI.100-1.pdf
```

The script downloads 12 sample pages (papers, a financial table, charts, a German form, handwriting, Chinese
documents) and the 48-page NIST AI 100-1 (AI Risk Management Framework, public domain) into `data/raw/` and
`data/samples/`, and records the source URL, licence and attribution of each in
[data/samples/manifest.json](data/samples/manifest.json). The sample fetcher downloads source documents for local
evaluation. The repository includes their provenance and benchmark measurements. The screenshots use public-domain
and openly licensed documents only (listed in [NOTICE](NOTICE)), and the parser tests use project-authored examples. Some sources are under arXiv's non-exclusive licence and
OmniDocBench declares no licence, so those documents, and the images and results derived from them, are kept out of
git (see `.gitignore`). Set `DOCLINGOCR_DATA` to use a different directory for `raw/` and `samples/`.

## Known limitations

- **Batched output can differ from batch size 1**
  ([details](docs/batching.md)). Output can differ
  from batch size 1. Source-text fidelity was comparable across batch sizes on the evaluated pages. bfloat16
  rounding flips near-tied greedy choices when the batch shape changes, and most differences are box coordinates
  moving by one grid unit; text differences concentrate in figures, charts and tables. Each batch size is
  reproducible. The default stays at batch size 1.
- Handwriting is read, but the model card notes that printed text is more accurate.
- Repetition loops are not handled: such a page runs to the token limit and is flagged `truncated`.
- Speed is plain Transformers generation. At batch size 1 on the benchmark RTX 4090, the 2B averaged 59 tokens/s
  and the 500M averaged 52.
- No authentication; see the note on local access under [Quick start](#quick-start).
- GPU OCR has been tested only on Windows 11 with an RTX 4090. On Linux, lint and the test suite pass in CI with
  a fake engine, but GPU OCR has not been run there. Other GPUs are untested; macOS is not supported.
- The server's job queue is in memory. Graceful shutdown cancels queued jobs. After a forced stop, queued
  documents may still show `queued`. Use *Run pending pages* to resume them.
- Formulas are typeset with KaTeX from a CDN and some of the model's LaTeX renders imperfectly.
- There is no automated UI test suite; the web front end was checked with screenshots only.
- Tags beyond what appeared in the 12 sample pages (forms, key/value, checkboxes, floating groups) are handled
  generically and have no test fixtures.

## Development

```bash
uv sync --no-install-package torch --no-install-package torchvision
uv run --no-sync ruff check .      # lint only; there is no formatter
uv run --no-sync pytest -q
```

These are the commands CI uses. The tests run without a GPU or model weights, and the large PyTorch download is
skipped. To actually run OCR you need a plain `uv sync`, as in [Quick start](#quick-start). The first command
above removes PyTorch from an environment that already has it; run `uv sync` again to restore it.

CI ([ci.yml](.github/workflows/ci.yml)) runs lint and the tests on `windows-latest` and `ubuntu-latest`. The tests
use a fake engine, so CI does no real OCR. End-to-end GPU OCR has only been run on Windows 11 with an RTX 4090.

Layout of `src/doclingocr/`:

| File | Role |
| --- | --- |
| `cli.py` | the `docling-ocr` command |
| `library.py` | document library on disk: folders, `document.json`, atomic writes, page ranges |
| `ingest.py` | pipeline: render, generate (single or batched), parse, save; resume, cancel, events |
| `engine.py` | model loading (2B/500M, density router), streamed and batched generation |
| `results.py` | page result building: parse, stats, docling-core conversion |
| `doclang.py` | streaming, tolerant DocLang parser (token based) |
| `tokens.py` | exact per-token text (byte-level BPE with incremental UTF-8 decoding) |
| `exports.py` | merged DoclingDocument and Markdown/HTML/JSON/DocLang, table CSVs, figure crops (no GPU) |
| `serve.py` | the web app's server: FastAPI over the library, job queue with one GPU worker, SSE events |
| `bench.py` | the 2B vs 500M benchmark |
| `web/` | front end: `index.html`, `app.css`, ES modules in `js/`; no build step |

The HTTP API used by the web app is listed in [docs/api.md](docs/api.md). The parser test fixtures are
project-authored. See [CONTRIBUTING.md](CONTRIBUTING.md) for how to report issues.

## Licence and acknowledgements

Docling OCR is licensed under the [Apache License 2.0](LICENSE). Third-party components and the sample data
sources are listed in [NOTICE](NOTICE). The model weights are IBM's and are downloaded from Hugging Face, not
redistributed here.

Thanks to the IBM Granite Docling team for the models and to the
[Docling project](https://github.com/docling-project) for docling-core and DocLang. This project is independent and
is not affiliated with or endorsed by IBM or the Docling project.
