# Batched generation: variation from batch size 1

Batched output (`--batch-size` above 1) is not token-identical to batch size 1. This is expected numerical variation, not an OCR regression. The investigation below is why batching stays opt-in.

Investigated on the benchmark machine (RTX 4090, torch 2.15.0+cu132, transformers 5.26.0, bfloat16; 2B @ `1a542535`, 500M @ `54ee2770`). The page set and the agreement table are in [benchmarks.md](benchmarks.md); batch size 2 was added here.

## Is batched output worse?

No. Scored against the source PDF text layers (20 of the 24 pages), fidelity is flat across batch sizes:

| | bs1 | bs2 | bs4 | bs8 |
| --- | ---: | ---: | ---: | ---: |
| 2B mean text similarity to source | 0.8575 | 0.8655 | 0.8584 | 0.8677 |
| 500M mean text similarity to source | 0.8566 | 0.8559 | 0.8552 | 0.8559 |

- Of 75 page-level differences from batch size 1, 42 are box coordinates only (38 of them by 1 of 512 grid units), 5 are structure tags, 2 are a reorder of the same words and 26 change text.
- Text changes go both ways. Batching introduced "Lohesh" for "Lokesh" (2B bs2) and dropped one chart axis row (500M); it also fixed "RHIS"→"RHS", "Adagard"→"Adagrad", "thirdparty"→"third-party" and two Chinese characters that batch size 1 got wrong.
- `doclaynet_p1_twocol` (the 0.65 page): every text difference is inside Figure 1, four page thumbnails with ~3 px text, where batch size 1 also invents text. Body text is identical.
- `form_de_gewerbeanmeldung`: same words; one note moves ahead of field 1, which matches the page. No field association changes.
- `transformer_p9_table`: cells shift by one column, but every run including batch size 1 emits 12 cells under a 13-column header.
- On 14 held-out pages, 7–8 are identical at batch size 4. Worst change: one table cell `93-94` read as `94-93` (500M).

## Cause

bfloat16 rounding at near-tied greedy decisions, not input handling.

- Input IDs, attention masks, pixel values, position IDs and output-to-page mapping are all correct (checked per row against the batch-size-1 inputs).
- First divergence on the worst page (2B, step 769): two neighbouring location tokens 0.125 logits apart, one bfloat16 rounding step. The batch moves logits by a median of 0.125.
- Batch position does not matter. Padding does not matter: the result is the same with 0 and 3,098 pad tokens, and 20 of the 24 pages share one input shape anyway. Two identical copies of a page in one batch still diverge.
- In float32, batched output is token-identical to batch size 1 (24/24 pages, both models).
- Batch size 1 in bfloat16 is not a privileged reference: float32 changes 11–14 of 24 pages relative to it, about as many as batching does.

## Changes tested

| change | result |
| --- | --- |
| Group by input length | Not implemented; drift is independent of padding |
| float32 final norm + logits head | No effect; the noise is in the decoder trunk |
| Whole model in float32 | Reproducible across batch sizes, but not more accurate. 500M: 2x VRAM, 19–40% less throughput. 2B: half the speed, so slower than not batching |

## Throughput (bfloat16, two passes in opposite order, no failures or truncation)

| model | bs1 | bs2 | bs4 | bs8 |
| --- | ---: | ---: | ---: | ---: |
| 500M pages/s | 0.063–0.065 | 0.095–0.098 | 0.130–0.133 | 0.163–0.166 |
| 2B pages/s | 0.070–0.072 | 0.083–0.084 | 0.117 | 0.121 (published run) |

Each batch size is itself reproducible run to run.

## Outcome

- Batching stays opt-in; no change to generation code.
- README, `docs/benchmarks.md` and the `--batch-size` help describe the variation.
- Found along the way: model loads followed `main`, and both model repos moved during the investigation (weights unchanged). The built-in models are pinned to the benchmarked commits, with `DOCLINGOCR_REVISION` as an override.
