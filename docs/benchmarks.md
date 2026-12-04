# Benchmarks (2026-12-04)

After fetching the demo data (`uv run python scripts/fetch_samples.py`), reproduce this configuration with `uv run docling-ocr bench --batch-sizes 1,4,8`; raw numbers in [`benchmarks.json`](benchmarks.json).

- Machine: NVIDIA GeForce RTX 4090 (24564 MiB), driver 610.88, Windows-11-10.0.26200-SP0, CPU Intel64 Family 6 Model 183 Stepping 1, GenuineIntel
- Software: Python 3.12.12, torch 2.15.0+cu132 (CUDA 13.2), transformers 5.26.0, docling-core 2.109.0
- Models: 2b `ibm-granite/granite-docling-v2-2b` @ `1a542535d21bf6cc423f9b0fa96e94641b65217a`, 500m `ibm-granite/granite-docling-v2-500m` @ `54ee27705cf09546fe711a6641a30fc65db52bf9`
- Page set (24 pages): first 12 pages of NIST AI 100-1 rendered at 144 DPI + the 12 sample pages (`scripts/fetch_samples.py`). Prompt `<doclang>`, greedy, `max_new_tokens=16384`, bfloat16, Transformers `generate` (no vLLM, no MTP).
- pages/s and tokens/s are wall clock over the whole set; s/page is per page (for batches: time until that page's EOS, so it includes waiting for the batch's other pages). Peak VRAM (GiB) is `torch.cuda.max_memory_allocated` (the driver/process overhead adds ~0.5-1 GB). Load time is with the weights already in the Hugging Face cache.
- The 500M runs its density router per page (one extra vision-encoder pass) and batches pages per route, as its model card describes.

## Speed

Reference decode speed (300 tokens, one page, batch size 1) measured before and after each model's runs: 2b 55.4 -> 57.0 tok/s, 500m 49.1 -> 52.2 tok/s. A large change means the machine's speed changed during the run and the rows are not comparable.

| model | batch | pages/s | tokens/s | s/page median | s/page max | peak VRAM GiB | load s | truncated | failed | docling-core failures | fine-route pages |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 2b | 1 | 0.070 | 59 | 10.38 | 68.32 | 5.56 | 5.2 | 0 | 0 | 0 | - |
| 2b | 4 | 0.118 | 98 | 11.11 | 115.76 | 9.82 | 5.2 | 0 | 0 | 0 | - |
| 2b | 8 | 0.121 | 104 | 12.04 | 144.7 | 15.01 | 5.2 | 0 | 0 | 0 | - |
| 500m | 1 | 0.062 | 52 | 11.77 | 75.18 | 1.56 | 2.5 | 0 | 0 | 0 | 2 |
| 500m | 4 | 0.126 | 104 | 11.74 | 80.23 | 2.11 | 2.5 | 0 | 0 | 0 | 2 |
| 500m | 8 | 0.161 | 135 | 12.11 | 77.35 | 2.11 | 2.5 | 0 | 0 | 0 | 2 |

## Batched vs batch size 1 (same model)

Outputs can differ from batch size 1: bfloat16 rounding differs between batch shapes and flips near-tied greedy choices, with or without padding (in float32, batched output is identical to batch size 1). Most differences are box coordinates moving by one grid unit; text differences concentrate in figures, charts and tables. Each batch size is itself reproducible. Source-text fidelity was comparable across batch sizes on the evaluated pages; details and a batch size 2 measurement are in [batching.md](batching.md).

| model | batch | pages with identical tokens | text similarity mean | min | element-count abs diff mean | max |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 2b | 4 | 14/24 | 0.9907 | 0.7834 | 0.17 | 4 |
| 2b | 8 | 13/24 | 0.9779 | 0.6489 | 0.5 | 10 |
| 500m | 4 | 10/24 | 0.9919 | 0.8464 | 0.42 | 6 |
| 500m | 8 | 8/24 | 0.9977 | 0.9743 | 0.38 | 6 |

## Agreement of the 500M with the 2B (not accuracy)

No ground truth is used. For each page, the 500M output (batch size 1) is compared with the 2B output (batch size 1): text similarity is 1 - normalized edit distance over the reading-order text of the parsed elements (whitespace-normalized); element diff is 500M minus 2B element count. A low value means the models disagree, not which one is right.

Mean similarity **0.9283**, median 0.995, min 0.6267; element-count abs diff mean 5.96, max 58.

| page | similarity | elements 2B | elements 500M | diff |
| --- | ---: | ---: | ---: | ---: |
| nist_p01 | 0.8085 | 5 | 6 | +1 |
| nist_p02 | 0.9973 | 8 | 7 | -1 |
| nist_p03 | 0.9980 | 5 | 5 | +0 |
| nist_p04 | 1.0000 | 3 | 3 | +0 |
| nist_p05 | 0.9945 | 15 | 14 | -1 |
| nist_p06 | 0.9955 | 9 | 9 | +0 |
| nist_p07 | 0.9958 | 9 | 9 | +0 |
| nist_p08 | 0.9973 | 8 | 8 | +0 |
| nist_p09 | 0.9985 | 12 | 12 | +0 |
| nist_p10 | 0.9995 | 11 | 11 | +0 |
| nist_p11 | 0.9993 | 10 | 10 | +0 |
| nist_p12 | 1.0000 | 9 | 9 | +0 |
| docling_report_p1 | 0.9991 | 13 | 13 | +0 |
| docling_report_p2_code | 0.9976 | 19 | 19 | +0 |
| doclaynet_p1_twocol | 0.7289 | 58 | 29 | -29 |
| transformer_p3_figure | 0.9097 | 42 | 22 | -20 |
| transformer_p9_table | 0.9469 | 10 | 10 | +0 |
| vae_p13_formulas | 0.9634 | 20 | 20 | +0 |
| cisco_annual_report_p48 | 0.9789 | 10 | 10 | +0 |
| egov_survey_charts | 0.6267 | 7 | 65 | +58 |
| form_de_gewerbeanmeldung | 0.7649 | 90 | 76 | -14 |
| handwritten_notes_en | 0.9568 | 21 | 21 | +0 |
| cn_research_report | 0.8288 | 38 | 20 | -18 |
| cn_newspaper | 0.7922 | 78 | 79 | +1 |
