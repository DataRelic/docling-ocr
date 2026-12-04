"""Model loading and generation for Granite Docling V2 (Transformers).

Two entry points share one loaded model:
  Engine.generate(image, ...)        one page, token-level callback with timestamps (timeline/live view)
  Engine.generate_batch(images, ...) N pages per `generate` call (left padding); per-page results

Models: "2b" (ibm-granite/granite-docling-v2-2b, default) and "500m" (ibm-granite/granite-docling-v2-500m).
The 500M model card adds a *density router*: one vision-encoder pass decides per page between the
64-token ("coarse") and 256-token ("fine") image route, and the inputs are prepared again with
`processor_kwargs={"fine_route": True}` for dense pages. Batches are grouped by route, as the card says.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from PIL import Image

log = logging.getLogger(__name__)

MODELS = {
    "2b": "ibm-granite/granite-docling-v2-2b",
    "500m": "ibm-granite/granite-docling-v2-500m",
}
DEFAULT_MODEL = "2b"
# Hub commits the built-in models are pinned to (the ones docs/benchmarks.md was measured on). Without a
# pin every load follows `main`: a push to the model repo can change results and makes the next load
# fetch a new snapshot. Other Hub ids follow `main`; DOCLINGOCR_REVISION overrides the pin.
MODEL_REVISIONS = {
    MODELS["2b"]: "1a542535d21bf6cc423f9b0fa96e94641b65217a",
    MODELS["500m"]: "54ee27705cf09546fe711a6641a30fc65db52bf9",
}
MAX_NEW_TOKENS = 16384

# The task prompts the model accepts (see model card). Exact spacing matters.
TASKS = ["ocr", "table", "formula", "picture", "code", "layout", "detailed"]


def default_model() -> str:
    """The configured default model as a Hub id: $DOCLINGOCR_MODEL ('2b', '500m' or a Hub id), else the 2B model.

    Read on every call, so the CLI, the web app and the engine all agree on one default."""
    return resolve_model(os.environ.get("DOCLINGOCR_MODEL") or DEFAULT_MODEL)


def __getattr__(name: str):  # MODEL_ID stays importable, resolved lazily instead of at import time
    if name == "MODEL_ID":
        return default_model()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def resolve_model(name: str | None) -> str:
    """'2b' / '500m' -> Hub id; anything containing '/' is taken as a Hub id as-is; empty -> the default model."""
    if not name:
        return default_model()
    if name.lower() in MODELS:
        return MODELS[name.lower()]
    if "/" in name:
        return name
    raise ValueError(f"unknown model {name!r}; choose one of {list(MODELS)} or a Hub id")


def model_revision(model_id: str) -> str | None:
    """Revision to load: DOCLINGOCR_REVISION if set, else the pinned commit, else None (`main`)."""
    return os.environ.get("DOCLINGOCR_REVISION") or MODEL_REVISIONS.get(model_id)


def model_alias(model_id: str) -> str:
    return next((k for k, v in MODELS.items() if v == model_id), model_id)


def build_prompt(tasks: list[str] | None) -> str:
    """'<doclang>' for the full page, else '<doclang> [<t1>, <t2>]' in canonical task order."""
    if not tasks:
        return "<doclang>"
    bad = [t for t in tasks if t not in TASKS]
    if bad:
        raise ValueError(f"unknown task(s): {bad}; supported: {TASKS}")
    ordered = [t for t in TASKS if t in tasks]
    return "<doclang> [" + ", ".join(f"<{t}>" for t in ordered) + "]"


def validate_prompt(prompt: str) -> str:
    prompt = prompt.strip()
    if prompt == "<doclang>":
        return prompt
    if not (prompt.startswith("<doclang> [") and prompt.endswith("]")):
        raise ValueError("prompt must be '<doclang>' or '<doclang> [<task>, ...]'")
    tasks = [t.strip() for t in prompt[len("<doclang> ["):-1].split(",")]
    names = [t[1:-1] if t.startswith("<") and t.endswith(">") else t for t in tasks]
    bad = [n for n in names if n not in TASKS]
    if bad or len(set(names)) != len(names):
        raise ValueError(f"unknown or repeated task(s) {bad or names}; supported: {TASKS}")
    # any task order is allowed; normalise the spacing the model is sensitive to
    return "<doclang> [" + ", ".join(f"<{n}>" for n in names) + "]"


def _cached_revision(model_id: str) -> str | None:
    """Snapshot hash of the locally cached model (…/snapshots/<hash>/config.json), at the revision
    that `Engine.load` would use."""
    try:
        from huggingface_hub import try_to_load_from_cache

        p = try_to_load_from_cache(model_id, "config.json", revision=model_revision(model_id))
        return Path(p).parent.name if isinstance(p, str) else None
    except Exception:  # noqa: BLE001
        return None


@dataclass
class GenToken:
    id: int
    text: str
    special: bool
    ms: float


@dataclass
class GenResult:
    tokens: list[GenToken] = field(default_factory=list)
    total_s: float = 0.0
    prefill_ms: float = 0.0
    vram_peak_gb: float = 0.0
    stop_reason: str = "eos"          # eos | max_new_tokens | cancelled | stopped
    input_tokens: int = 0
    image_tiles: int = 0
    route: str | None = None          # 500M density router: "coarse" | "fine"; None for the 2B
    batch_size: int = 1


class Engine:
    """Loads the model once; generation is serialised with a lock (one GPU job at a time)."""

    def __init__(self, model_id: str | None = None, device: str = "cuda"):
        self.model_id = resolve_model(model_id)
        self.device = device
        self.model = None
        self.processor = None
        self.token_texts = None
        self.revision: str | None = None
        self._load_lock = threading.Lock()
        self.gpu_lock = threading.Lock()
        self.load_s: float | None = None
        self.has_router = False

    @property
    def loaded(self) -> bool:
        return self.model is not None

    def load(self) -> None:
        with self._load_lock:
            if self.model is not None:
                return
            import torch
            from transformers import AutoModelForImageTextToText, AutoProcessor

            from .tokens import TokenTexts

            if self.device == "cuda" and not torch.cuda.is_available():
                raise RuntimeError("CUDA is not available in this environment (check the torch build)")
            t0 = time.perf_counter()
            revision = model_revision(self.model_id)
            processor = AutoProcessor.from_pretrained(self.model_id, revision=revision)
            # use_kernels=False: Transformers 5 otherwise tries Hub kernels that need Triton,
            # which is not available on Windows.
            model = AutoModelForImageTextToText.from_pretrained(
                self.model_id, revision=revision, dtype=torch.bfloat16, device_map=self.device, use_kernels=False)
            model.eval()
            token_texts = TokenTexts(processor.tokenizer)
            revision = getattr(model.config, "_commit_hash", None) or _cached_revision(self.model_id)
            has_router = getattr(getattr(model, "model", None), "density_router", None) is not None
            self.processor, self.token_texts = processor, token_texts
            self.revision, self.has_router = revision, has_router
            self.load_s = time.perf_counter() - t0
            self.model = model  # loaded becomes true only once all dependencies are ready

    def unload(self) -> None:
        """Drop the model and free its VRAM (e.g. before loading the other model)."""
        with self._load_lock, self.gpu_lock:
            if self.model is None:
                return
            self.model = self.processor = self.token_texts = None
            import gc

            gc.collect()
            try:
                import torch

                torch.cuda.empty_cache()
            except Exception:  # noqa: BLE001
                log.debug("Could not clear the CUDA cache after unloading %s", self.model_id, exc_info=True)

    # ------------------------------------------------------------------ inputs
    def _inputs(self, images: list[Image.Image], prompt: str, fine_route: bool | None):
        import torch

        convs = [[{"role": "user", "content": [
            {"type": "image", "image": im.convert("RGB")},
            {"type": "text", "text": prompt},
        ]}] for im in images]
        kw: dict = {}
        if fine_route is not None:
            kw["fine_route"] = fine_route
        if len(images) > 1:
            kw.update(padding=True, padding_side="left")
        return self.processor.apply_chat_template(
            convs if len(images) > 1 else convs[0], add_generation_prompt=True, tokenize=True,
            return_dict=True, return_tensors="pt", processor_kwargs=kw or None,
        ).to(self.model.device, dtype=torch.bfloat16)

    def route(self, image: Image.Image, prompt: str = "<doclang>") -> bool | None:
        """500M density router: True = fine (256 tokens/tile). None for models without a router."""
        if not self.has_router:
            return None
        import torch

        inputs = self._inputs([image], prompt, fine_route=False)
        with torch.inference_mode():
            return bool(self.model.model.predict_fine_route(
                inputs["pixel_values"], inputs["pixel_attention_mask"])[0])

    @staticmethod
    def _tiles(inputs) -> int:
        pv = inputs.get("pixel_values")
        return int(pv.shape[1]) if pv is not None and pv.dim() == 5 else 0

    # ------------------------------------------------------------------ single page, streamed
    def generate(self, image: Image.Image, prompt: str,
                 on_token: Callable[[int, GenToken], None] | None = None,
                 max_new_tokens: int = MAX_NEW_TOKENS,
                 stop_event: threading.Event | None = None) -> GenResult:
        self.load()
        import torch
        from transformers import StoppingCriteria, StoppingCriteriaList
        from transformers.generation.streamers import BaseStreamer

        model = self.model
        eos_id = self.processor.tokenizer.eos_token_id
        result = GenResult()
        stream = self.token_texts.stream()

        class Recorder(BaseStreamer):
            def __init__(self):
                self.prompt_seen = False
                self.t0 = 0.0

            def put(self, value):
                if not self.prompt_seen:      # first call carries the prompt ids
                    self.prompt_seen = True
                    self.t0 = time.perf_counter()
                    return
                for tid in value.reshape(-1).tolist():
                    ms = (time.perf_counter() - self.t0) * 1000.0
                    text, special = stream.push(int(tid))
                    tok = GenToken(int(tid), text, special, round(ms, 2))
                    result.tokens.append(tok)
                    if on_token is not None:
                        on_token(len(result.tokens) - 1, tok)

            def end(self):
                pass

        class Stop(StoppingCriteria):
            def __call__(self, input_ids, scores, **kwargs):
                stop = stop_event is not None and stop_event.is_set()
                return torch.full((input_ids.shape[0],), stop, dtype=torch.bool, device=input_ids.device)

        with self.gpu_lock:
            fine = self.route(image, prompt)
            result.route = None if fine is None else ("fine" if fine else "coarse")
            inputs = self._inputs([image], prompt, fine_route=fine)
            result.input_tokens = int(inputs["input_ids"].shape[1])
            result.image_tiles = self._tiles(inputs)
            torch.cuda.reset_peak_memory_stats()
            rec = Recorder()
            t0 = time.perf_counter()
            with torch.inference_mode():
                model.generate(**inputs, max_new_tokens=max_new_tokens, do_sample=False,
                               streamer=rec, stopping_criteria=StoppingCriteriaList([Stop()]))
            result.total_s = time.perf_counter() - t0
            result.vram_peak_gb = round(torch.cuda.max_memory_allocated() / 2**30, 3)
        if result.tokens:
            result.prefill_ms = result.tokens[0].ms
        result.stop_reason = _stop_reason(result.tokens, eos_id, max_new_tokens, stop_event)
        return result

    # ------------------------------------------------------------------ several pages per generate()
    def generate_batch(self, images: list[Image.Image], prompt: str,
                       max_new_tokens: int = MAX_NEW_TOKENS,
                       stop_event: threading.Event | None = None,
                       on_progress: Callable[[list[int]], None] | None = None,
                       on_row_token: Callable[[int, int, GenToken], None] | None = None) -> list[GenResult]:
        """Run the pages in as few `generate` calls as possible (one per density route).

        `on_progress(counts)` is called after every decoding step with the number of tokens each page
        (in input order) has produced so far. `on_row_token(row, i, token)` is called for every token a
        page produces (row = the page's position in `images`, i = the token's index in that page), up to
        and including its EOS, before that step's `on_progress`. Per-page `total_s` is the time until
        that page's EOS."""
        self.load()
        if len(images) == 1:
            def one(i: int, t: GenToken) -> None:
                if on_row_token is not None:
                    on_row_token(0, i, t)
                if on_progress is not None:
                    on_progress([i + 1])

            r = self.generate(images[0], prompt, max_new_tokens=max_new_tokens, stop_event=stop_event,
                              on_token=one if (on_progress or on_row_token) else None)
            return [r]

        results: list[GenResult | None] = [None] * len(images)
        counts = [0] * len(images)
        with self.gpu_lock:
            routes = [self.route(im, prompt) for im in images]
            groups: dict[bool | None, list[int]] = {}
            for i, r in enumerate(routes):
                groups.setdefault(r, []).append(i)
            for fine, idx in groups.items():
                if stop_event is not None and stop_event.is_set():
                    break
                part = self._generate_group([images[i] for i in idx], prompt, fine, max_new_tokens,
                                            stop_event, idx, counts, on_progress, on_row_token)
                for i, r in zip(idx, part):
                    results[i] = r
        for i, r in enumerate(results):
            if r is None:   # cancelled before its group ran
                results[i] = GenResult(stop_reason="cancelled", batch_size=len(images))
        return results  # type: ignore[return-value]

    def _generate_group(self, images, prompt, fine, max_new_tokens, stop_event, idx, counts, on_progress,
                        on_row_token=None):
        import torch
        from transformers import StoppingCriteria, StoppingCriteriaList
        from transformers.generation.streamers import BaseStreamer

        eos_id = self.processor.tokenizer.eos_token_id
        n = len(images)
        inputs = self._inputs(images, prompt, fine_route=fine)
        mask = inputs["attention_mask"]
        input_lens = mask.sum(dim=1).tolist()
        tiles = self._tiles(inputs)
        step_ms: list[float] = []
        done_ms: list[float | None] = [None] * n
        # Every row's tokens are decoded as they arrive, each row with its own incremental decoder
        # (a multi-byte character split over tokens must not mix bytes of two pages). They become the
        # results as they are; a row's padding after its EOS is not part of it.
        streams = [self.token_texts.stream() for _ in range(n)]
        toks: list[list[GenToken]] = [[] for _ in range(n)]

        class Counter(BaseStreamer):
            def __init__(self):
                self.prompt_seen = False
                self.t0 = 0.0

            def put(self, value):
                if not self.prompt_seen:
                    self.prompt_seen = True
                    self.t0 = time.perf_counter()
                    return
                ms = (time.perf_counter() - self.t0) * 1000.0
                step_ms.append(round(ms, 2))
                for j, tid in enumerate(value.reshape(-1).tolist()):
                    if done_ms[j] is None:
                        counts[idx[j]] += 1
                        text, special = streams[j].push(int(tid))
                        tok = GenToken(int(tid), text, special, round(ms, 2))
                        toks[j].append(tok)
                        if tid == eos_id:
                            done_ms[j] = ms
                        if on_row_token is not None:
                            on_row_token(idx[j], len(toks[j]) - 1, tok)
                if on_progress is not None:
                    on_progress(list(counts))

            def end(self):
                pass

        class Stop(StoppingCriteria):
            def __call__(self, input_ids, scores, **kwargs):
                stop = stop_event is not None and stop_event.is_set()
                return torch.full((input_ids.shape[0],), stop, dtype=torch.bool, device=input_ids.device)

        torch.cuda.reset_peak_memory_stats()
        t0 = time.perf_counter()
        with torch.inference_mode():
            self.model.generate(**inputs, max_new_tokens=max_new_tokens, do_sample=False,
                                streamer=Counter(), stopping_criteria=StoppingCriteriaList([Stop()]))
        total = time.perf_counter() - t0
        vram = round(torch.cuda.max_memory_allocated() / 2**30, 3)
        results = []
        for j in range(n):
            r = GenResult(tokens=toks[j], total_s=(done_ms[j] / 1000.0) if done_ms[j] is not None else total,
                          prefill_ms=step_ms[0] if step_ms else 0.0, vram_peak_gb=vram,
                          input_tokens=int(input_lens[j]), image_tiles=tiles,
                          route=None if fine is None else ("fine" if fine else "coarse"), batch_size=n)
            r.stop_reason = _stop_reason(toks[j], eos_id, max_new_tokens, stop_event)
            results.append(r)
        return results


def _stop_reason(tokens: list[GenToken], eos_id: int, max_new_tokens: int,
                 stop_event: threading.Event | None) -> str:
    if tokens and tokens[-1].id == eos_id:
        return "eos"
    if stop_event is not None and stop_event.is_set():
        return "cancelled"
    if len(tokens) >= max_new_tokens:
        return "max_new_tokens"
    return "stopped"
