# Changelog

All notable changes to this project are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## Unreleased

- Updated KaTeX from 0.16.9 to 0.19.1, which includes upstream security fixes, and added integrity hashes to its CDN tags.
- Live view at batch sizes above 1: every page of a batch streams its tokens, and any of them can be watched from the page rail. A single leftover page and the page-by-page retry after a failed batch are live too.
- The live view shows the DocLang tokens under the rendered output, like the Replay tab.
- Fixed the Document screen showing a stale page after Cancel, after a reconnect, or when a re-run is queued, and losing the live caret when a run starts on the Replay tab. The page title no longer keeps the previous page's figures when the view follows a run onto a page that run added.
- Log server, model, job and page activity to stdout, with a `--log-level` option on both serving entry points.
- Show successful inline export previews and model-loading progress bars at `DEBUG` only. Export downloads and failed requests still appear at `INFO`.
- Fixed a rejected full re-run (changed model or prompt with an invalid page range) deleting the saved page results.
- Stopping the server now cancels queued jobs and saves their documents as `cancelled`; requests for new work during shutdown get `503`.
- Fixed a failed model load leaving the document's run record open, and a failed tokenizer setup leaving the model reported as loaded.
- `--preload` now loads the model on the GPU worker thread, so it cannot overlap a job.
- Uploads, re-runs, deletes and export rebuilds of the same document are handled one at a time.
- Server startup reclaims abandoned upload staging folders while preserving uploads owned by live processes or other hosts.
- A browser that falls behind on the event stream is reconnected with fresh state instead of silently missing events.
- A corrupt `document.json` is reported and skipped instead of being ignored or stopping the server from starting.
- Pinned the built-in 2B and 500M models to the revisions used in the benchmark. Set `DOCLINGOCR_REVISION` to choose another revision.
- Documented the measured effect of batch size on output and source-text fidelity.
- Renamed `DOCLING_OCR_HOME` to `DOCLINGOCR_HOME`; `DOCLINGOCR_MODEL` now sets the default model for the CLI, API and web app; the sample fetcher honours `DOCLINGOCR_DATA`.
- Replaced sample-derived parser fixtures with project-authored examples.
- Fixed the web app staying on "Connecting…" when a tracker blocker refused to load `pageview.js`; the file is now `viewer.js`.
- Fixed the Cancel button not responding while a job is running.
- Fixed Ctrl+C not stopping `docling-ocr serve` while a browser tab is open; it now cancels the running job and exits.
- New Library screenshot from public-domain and openly licensed documents, with sources listed in NOTICE.
