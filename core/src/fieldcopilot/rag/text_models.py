"""CPU inference for the two text-only models shipped in the retrieval configuration.

Pin the exact ONNX export and its tokenizer together. The Hub cache layout is
the same as before, so prewarmed offline deployments can reuse their snapshots.
"""
from __future__ import annotations

import os
from pathlib import Path

import numpy as np

BGE = "BAAI/bge-small-en-v1.5"
MINILM = "Xenova/ms-marco-MiniLM-L-6-v2"
# Repository, revision and graph within that revision.
EXPORTS = {
    BGE: ("Qdrant/bge-small-en-v1.5-onnx-Q", "aa8f8b060edb00e03bfdd08813a2949946c8ba55", "model_optimized.onnx"),
    MINILM: (MINILM, "a09144355adeed5f58c8ed011d209bf8ee5a1fec", "onnx/model.onnx"),
}


def model_cache(cache_dir: str | None) -> str | None:
    if cache_dir or os.environ.get("FIELD_MODEL_CACHE"):
        return cache_dir or os.environ["FIELD_MODEL_CACHE"]
    legacy = Path("D:/cache/fastembed")
    return str(legacy) if os.name == "nt" and legacy.is_dir() else None


class TextModel:
    """Both exports use BERT inputs, right padding and a 512-token window."""

    def __init__(self, name: str, cache_dir: str | None = None):
        from huggingface_hub import hf_hub_download
        from onnxruntime import InferenceSession
        from tokenizers import Tokenizer

        repo, revision, graph = EXPORTS[name]

        def asset(filename: str) -> str:
            return hf_hub_download(repo, filename, revision=revision, cache_dir=model_cache(cache_dir),
                                   token=False)

        self.tokenizer = Tokenizer.from_file(asset("tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=512)
        self.tokenizer.enable_padding(pad_id=0, pad_token="[PAD]")
        self.session = InferenceSession(asset(graph), providers=["CPUExecutionProvider"])

    def predict(self, batch: list[str] | list[tuple[str, str]]) -> np.ndarray:
        tokens = self.tokenizer.encode_batch(batch)
        inputs = {
            "input_ids": np.array([t.ids for t in tokens], dtype=np.int64),
            "attention_mask": np.array([t.attention_mask for t in tokens], dtype=np.int64),
            "token_type_ids": np.array([t.type_ids for t in tokens], dtype=np.int64),
        }
        # BGE returns the hidden states (take CLS), MiniLM a single relevance logit.
        # Copy the slice so a small result does not hold the whole sequence in memory.
        return self.session.run(None, inputs)[0][:, 0].copy()

    def passage_embed(self, texts: list[str]) -> np.ndarray:
        return np.concatenate([self.predict(texts[i:i + 256]) for i in range(0, len(texts), 256)])

    def query_embed(self, text: str) -> np.ndarray:
        return self.predict([text])

    def rerank(self, query: str, texts: list[str]) -> np.ndarray:
        return np.concatenate([self.predict([(query, text) for text in texts[i:i + 64]])
                               for i in range(0, len(texts), 64)])
