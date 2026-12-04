from doclingocr.engine import MODEL_REVISIONS, MODELS, model_revision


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
