# HTTP API

`docling-ocr serve` exposes the JSON API its web app uses. It is not a stable public API: it may change
between versions. There is no authentication; the server binds to 127.0.0.1 by default.

| Endpoint | Purpose |
| --- | --- |
| `GET /api/status` | GPU name and VRAM (from `nvidia-smi`), loaded model, library path, queue |
| `GET /api/events` | Server-Sent Events for everything: `hello` (status + jobs on connect), `job_queued/started/progress/finished`, ingest events (`doc_started`, `page_started`, `page_finished`, `exports_built`, ...), `page_tokens` (live tokens of one page with parsed elements, sent about 8 times a second per page being generated; `start` is the index of the first token, `attempt` changes when a page is generated again and the client must start that page over, `batch` is true for a page generated together with others), `status`, `doc_updated`, `doc_deleted` |
| `GET /api/documents`, `GET/DELETE /api/documents/{id}` | list, one document (+ active job, folder, pages with timelines), delete |
| `GET /api/documents/{id}/pages/{n}` | page result + a token/element view for the UI |
| `GET /api/documents/{id}/pages/{n}/image`, `.../thumb`, `.../trace` | page PNG, JPEG thumbnail, recorded timeline |
| `GET /api/documents/{id}/live` | tokens so far of a page being generated: `?page=n` asks for that page, otherwise (or if it is not in flight) the default live page; `page` in the answer says which one (null: none) and `live_pages` lists every page in flight |
| `POST /api/ingest` | multipart `files` + `model` (default: `$DOCLINGOCR_MODEL`, else `2b`), `prompt` or `tasks`, `pages`, `batch_size`, `record_timeline` |
| `POST /api/documents/{id}/run` | re-run: `{model (default: the document's own model), prompt\|tasks, pages, force, retry_failed, batch_size, record_timeline}` |
| `GET /api/jobs`, `POST /api/jobs/{job}/cancel` | queue and recent jobs, cancel |
| `POST /api/documents/{id}/exports` | rebuild exports |
| `GET /api/documents/{id}/exports/{path}` | one export file (`?download=1` for an attachment) |
| `GET /api/documents/{id}/exports.zip` | all exports (`?formats=md,tables,...`) |

Jobs run one at a time on one GPU worker thread. Requests that change one document (upload of the same file,
re-run, delete, rebuild exports) are handled one at a time per document. The job queue is kept in memory. On a
normal stop (Ctrl+C) the running job is cancelled at its next token and every queued job is cancelled; their
documents are saved as `cancelled` and "Run pending pages" starts them again. If the process is killed instead,
a running document is marked `interrupted` at the next start and a queued one stays `queued`.

While the server is stopping, `POST /api/ingest`, `POST /api/documents/{id}/run` and `GET /api/events` answer
`503`, and so does `DELETE /api/documents/{id}` for a document whose queued job the shutdown is cancelling. A
client that reads `/api/events` too slowly has its stream closed; when it reconnects, `hello` carries the current
status and jobs.

The file layout behind these endpoints is described in [library-format.md](library-format.md).
