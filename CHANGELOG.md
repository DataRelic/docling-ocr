# Changelog

All notable changes to this project are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## Unreleased

- Pinned the built-in 2B and 500M models to the revisions used in the benchmark. Set `DOCLINGOCR_REVISION` to choose another revision.
- Documented the measured effect of batch size on output and source-text fidelity.
- Renamed `DOCLING_OCR_HOME` to `DOCLINGOCR_HOME`; `DOCLINGOCR_MODEL` now sets the default model for the CLI, API and web app; the sample fetcher honours `DOCLINGOCR_DATA`.
- Replaced sample-derived parser fixtures with project-authored examples.
