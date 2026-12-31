"""Exercise the real tokenizer with tiny synthetic inputs. CI needs no model downloads."""
import os

import numpy as np
import pytest
from tokenizers import Tokenizer, models, pre_tokenizers, processors

from fieldcopilot.rag.embeddings import build_embedder
from fieldcopilot.rag.rerank import CrossEncoderReranker
from fieldcopilot.rag.text_models import BGE, EXPORTS, MINILM


@pytest.fixture
def local_models(monkeypatch, tmp_path):
    tokenizer = Tokenizer(models.WordLevel({"[PAD]": 0, "[UNK]": 1, "api": 2, "db": 3}, unk_token="[UNK]"))
    tokenizer.pre_tokenizer = pre_tokenizers.Whitespace()
    tokenizer.post_processor = processors.TemplateProcessing(single="$A", pair="$A $B:1")
    tokenizer.save(str(tmp_path / "tokenizer.json"))
    monkeypatch.setenv("FIELD_MODEL_CACHE", str(tmp_path))
    calls = []

    def asset(repo, filename, *, revision, cache_dir, token):
        assert cache_dir == str(tmp_path)
        assert token is False
        assert any(repo == r and revision == commit and filename in {"tokenizer.json", model}
                   for r, commit, model in EXPORTS.values())
        return str(tmp_path / filename)

    class Session:
        def __init__(self, path, providers):
            assert providers == ["CPUExecutionProvider"]
            self.reranker = path == str(tmp_path / EXPORTS[MINILM][2])

        def run(self, outputs, inputs):
            calls.append(inputs)
            rows = len(inputs["input_ids"])
            if self.reranker:
                return [np.arange(rows, dtype=np.float32)[:, None]]
            states = np.zeros((rows, 2, 384), dtype=np.float32)
            states[:, 0, 0] = 5
            states[:, 1, 1] = 10  # mean pooling would leak this value into vectors
            return [states]

    monkeypatch.setattr("huggingface_hub.hf_hub_download", asset)
    monkeypatch.setattr("onnxruntime.InferenceSession", Session)
    return calls


def test_fastembed_setting_preserves_cls_normalization_and_padding(local_models):
    embedder = build_embedder("fastembed")
    assert embedder.name == BGE and embedder.dim == 384
    assert embedder.embed_documents([]).shape == (0, 384)
    docs = embedder.embed_documents(["api db", "api"])
    assert docs.shape == (2, 384)
    np.testing.assert_array_equal(docs[:, :2], [[1, 0], [1, 0]])
    np.testing.assert_array_equal(local_models[0]["attention_mask"], [[1, 1], [1, 0]])
    np.testing.assert_array_equal(embedder.embed_query("api " * 600), docs[0])
    assert local_models[1]["input_ids"].shape == (1, 512)


def test_reranker_keeps_query_and_passage_segment_ids(local_models):
    from types import SimpleNamespace

    hits = [SimpleNamespace(chunk=SimpleNamespace(index_text=text)) for text in ["api", "db"]]
    ranker = CrossEncoderReranker()
    assert ranker.rerank("db", []) == []
    assert ranker.rerank("db", hits) == hits[::-1]
    np.testing.assert_array_equal(local_models[0]["input_ids"], [[3, 2], [3, 3]])
    np.testing.assert_array_equal(local_models[0]["token_type_ids"], [[0, 1], [0, 1]])
    assert all(array.dtype == np.int64 for array in local_models[0].values())


@pytest.mark.skipif(os.getenv("FIELD_TEST_TEXT_MODELS") != "1", reason="requires both cached ONNX exports")
def test_cached_embeddings_and_scores_against_reference():
    # Independent reference values from FastEmbed 0.10.1 on the same pinned exports.
    model = build_embedder("fastembed")
    vector = model.embed_query("hello")
    np.testing.assert_allclose(vector[:5], [-0.06432537, -0.0628787, 0.05967535, -0.06246536, -0.01319445],
                               atol=0.001)
    docs = model.embed_documents(["restart the api", "insurance certification"])
    np.testing.assert_allclose(np.linalg.norm(docs, axis=1), [1, 1], atol=1e-6)
    ranker = CrossEncoderReranker()
    scores = ranker._model.rerank("how reboot", ["restart the api", "insurance certification"])
    np.testing.assert_allclose(scores, [-6.716815, -11.327415], atol=0.01)
