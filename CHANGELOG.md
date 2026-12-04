# Changelog

All notable changes to this project are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## Unreleased

- Log server, model, job and page activity to stdout, with a `--log-level` option on both serving entry points.

- Pinned the built-in 2B and 500M models to the revisions used in the benchmark. Set `DOCLINGOCR_REVISION` to choose another revision.
- Documented the measured effect of batch size on output and source-text fidelity.
- Renamed `DOCLING_OCR_HOME` to `DOCLINGOCR_HOME`; `DOCLINGOCR_MODEL` now sets the default model for the CLI, API and web app; the sample fetcher honours `DOCLINGOCR_DATA`.
- Replaced sample-derived parser fixtures with project-authored examples.
- Fixed the web app staying on "Connecting…" when a tracker blocker refused to load `pageview.js`; the file is now `viewer.js`.
- Fixed the Cancel button not responding while a job is running.
- Fixed Ctrl+C not stopping `docling-ocr serve` while a browser tab is open; it now cancels the running job and exits.
- New Library screenshot from public-domain and openly licensed documents, with sources listed in NOTICE.
