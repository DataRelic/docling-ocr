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
