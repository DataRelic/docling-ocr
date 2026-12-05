# Contributing

Bug reports and small fixes are welcome. This is a small project with one maintainer, so please open an
issue before starting anything large.

## Setup

```bash
git clone https://github.com/DataRelic/docling-ocr
cd docling-ocr
uv sync --no-install-package torch --no-install-package torchvision
```

This is enough for tests and lint: the tests do not need a GPU or the model weights, and the large PyTorch
download is skipped. To run the app on a GPU you need the full install, which adds the CUDA build of PyTorch
from the PyTorch index (see `pyproject.toml`):

```bash
uv sync
```

## Tests and lint

```bash
uv run --no-sync python -m pytest -q
uv run --no-sync ruff check .
```

Ruff is used for lint rules only (pyflakes, pycodestyle errors, import order); there is no formatter.
Please keep changes focused and match the surrounding style.

## Reporting issues

Open an issue at https://github.com/DataRelic/docling-ocr/issues. Useful details: operating system, GPU and
driver, the command or screen where it happened, whether it was the 2B or the 500M model, the batch size,
and the error text. Do not attach documents you do not have the right to share.
