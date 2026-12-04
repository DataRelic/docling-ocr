import sys
from types import SimpleNamespace

import pytest

from doclingocr.engine import MODEL_REVISIONS, MODELS, Engine, model_revision


def test_builtin_models_are_pinned_to_full_commit_hashes():
    assert set(MODEL_REVISIONS) == set(MODELS.values())
    for rev in MODEL_REVISIONS.values():
        assert len(rev) == 40 and all(c in "0123456789abcdef" for c in rev)


def test_model_revision_pin_env_override_and_custom_ids(monkeypatch):
    monkeypatch.delenv("DOCLINGOCR_REVISION", raising=False)
    assert model_revision(MODELS["2b"]) == MODEL_REVISIONS[MODELS["2b"]]
    assert model_revision("someone/other-model") is None      # other Hub ids follow main
    monkeypatch.setenv("DOCLINGOCR_REVISION", "abc123")
    assert model_revision(MODELS["2b"]) == "abc123"
    assert model_revision("someone/other-model") == "abc123"


def test_load_can_retry_after_tokenizer_setup_fails(monkeypatch):
    from doclingocr import tokens

    tokenizer = object()
    processor = SimpleNamespace(tokenizer=tokenizer)
    model = SimpleNamespace(eval=lambda: None, config=SimpleNamespace(_commit_hash="revision"))
    stub = SimpleNamespace(AutoProcessor=SimpleNamespace(from_pretrained=lambda *a, **k: processor),
                           AutoModelForImageTextToText=SimpleNamespace(from_pretrained=lambda *a, **k: model))
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(bfloat16=object()))
    monkeypatch.setitem(sys.modules, "transformers", stub)

    def bad_token_texts(_):
        raise ValueError("tokenizer setup failed")

    monkeypatch.setattr(tokens, "TokenTexts", bad_token_texts)
    engine = Engine(device="cpu")
    with pytest.raises(ValueError, match="tokenizer setup failed"):
        engine.load()
    assert not engine.loaded
    assert engine.model is engine.processor is engine.token_texts is None

    monkeypatch.setattr(tokens, "TokenTexts", lambda value: value)
    engine.load()
    assert engine.loaded and engine.model is model and engine.processor is processor
    assert engine.token_texts is tokenizer and engine.revision == "revision"


# ---------------------------------------------------------------------------- batch streaming
class _Added:
    def __init__(self, content):
        self.content, self.special = content, True


class _Tokenizer:
    """Byte-level pieces: 'Ã' and '©' are the two bytes of 'é' (C3 A9) in GPT-2's byte alphabet."""

    eos_token_id = 0
    added_tokens_decoder = {0: _Added("<|end_of_text|>"), 1: _Added("<text>")}
    pieces = {10: "Ã", 11: "©", 12: "Ġx"}

    def convert_ids_to_tokens(self, i):
        return self.pieces[i]


def test_generate_batch_streams_each_row_with_its_own_decoder(monkeypatch):
    torch = __import__("pytest").importorskip("torch")
    from types import SimpleNamespace

    from doclingocr.engine import Engine
    from doclingocr.tokens import TokenTexts

    # row 0: <text> é EOS              (finishes at step 4, then gets padding = EOS ids)
    # row 1: <text> é x x EOS          (the é bytes of both rows arrive in the same steps)
    steps = [[1, 1], [10, 10], [11, 11], [0, 12], [0, 12], [0, 0]]

    class Model:
        device = "cpu"

        def generate(self, input_ids, attention_mask, streamer, **kw):
            streamer.put(input_ids)                      # the prompt comes first
            for s in steps:
                streamer.put(torch.tensor(s))
            streamer.end()
            return torch.cat([input_ids, torch.tensor(steps).T], dim=1)

    eng = Engine("2b", device="cpu")
    eng.model, eng.processor = Model(), SimpleNamespace(tokenizer=_Tokenizer())
    eng.token_texts = TokenTexts(_Tokenizer())
    monkeypatch.setattr(eng, "_inputs", lambda images, prompt, fine_route: {
        "input_ids": torch.zeros((2, 3), dtype=torch.long), "attention_mask": torch.ones((2, 3), dtype=torch.long)})
    monkeypatch.setattr(torch.cuda, "reset_peak_memory_stats", lambda: None)
    monkeypatch.setattr(torch.cuda, "max_memory_allocated", lambda: 0)

    seen: list[tuple[int, int, str]] = []
    progress: list[list[int]] = []
    res = eng.generate_batch([None, None], "<doclang>", on_progress=progress.append,
                             on_row_token=lambda row, i, t: seen.append((row, i, t.text)))
    assert [t.text for t in res[0].tokens] == ["<text>", "", "é", "<|end_of_text|>"]
    assert [t.text for t in res[1].tokens] == ["<text>", "", "é", " x", " x", "<|end_of_text|>"]
    assert [r.stop_reason for r in res] == ["eos", "eos"]
    # every result token was streamed once, in order, and nothing after a row's EOS
    for row, r in enumerate(res):
        assert [(i, text) for rr, i, text in seen if rr == row] == [(i, t.text) for i, t in enumerate(r.tokens)]
    assert progress[-1] == [4, 6]
    assert res[1].tokens[3].ms >= res[1].tokens[2].ms
