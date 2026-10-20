"""Vectors for the fallback's role matching: a small CPU embedding model when available, else lexical TF-IDF.

* FastEmbedModel: BAAI/bge-small-en-v1.5 through fastembed (quantized ONNX on CPU, about 0.08 s per 700-character text
  on 2 threads). Imported lazily: any failure (package missing, model download blocked) -> None, and enrich.py uses
  the lexical vectors instead, so the fallback never depends on Hugging Face being up. The model cache is fastembed's
  (FASTEMBED_CACHE_PATH; the workflow caches it with actions/cache).
* LexicalSpace: TF-IDF (unigrams + bigrams, title counted 3x, role aliases 2x) with idf fitted on the role texts only,
  so a job's match never depends on the other jobs of the run (the same job always gets the same role). Only cosine
  similarity to the roles is needed, so vectors are kept on the role vocabulary (job norms still use every job term,
  at idf 1). Measured against batch idf (validate.py, lexical): role 0.570 -> 0.571, category 0.741 -> 0.757, scope
  recall 0.882 -> 0.905 (ATS rows 0.784 -> 0.830), mode B precision 0.887 -> 0.873 with the lexical margin 0.02.

Env: FALLBACK_EMBED_MODEL (default BAAI/bge-small-en-v1.5), FALLBACK_EMBED_THREADS (default: all cores),
FALLBACK_EMBED_LOCAL_ONLY=1 (load the cached model without contacting Hugging Face). A failed load costs about 45 s
(fastembed retries the download 3 times) and then everything is matched lexically.
"""
import collections
import math
import os
import re
import time

import numpy as np

DEFAULT_MODEL = "BAAI/bge-small-en-v1.5"
MODEL_LABEL = "bge-small"
BATCH_SIZE = 32

STOP_WORDS = frozenset(
    "a an and the of to in for with on at by or is are be as from we you our your will this that it job role team work"
    " experience years year skills ability strong good knowledge".split()
)
TOKEN_RE = re.compile(r"[a-z0-9+#./]+")


def normalize(matrix):
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    return matrix / np.where(norms == 0, 1, norms)


class FastEmbedModel:
    """fastembed TextEmbedding wrapper. embed() stops after the deadline (time.monotonic()) and returns what it has."""

    def __init__(self, model):
        self._model = model
        self.label = MODEL_LABEL

    @classmethod
    def load(cls, model_name=None, threads=None, cache_dir=None):
        """The model, or (None, reason) when it cannot be loaded. Returns (model or None, seconds, error or None)."""
        started = time.monotonic()
        try:
            from fastembed import TextEmbedding  # lazy: optional dependency
            name = model_name or os.getenv("FALLBACK_EMBED_MODEL") or DEFAULT_MODEL
            threads = threads or int(os.getenv("FALLBACK_EMBED_THREADS") or 0) or os.cpu_count() or 1
            kwargs = {"threads": threads}
            if cache_dir or os.getenv("FASTEMBED_CACHE_PATH"):
                kwargs["cache_dir"] = str(cache_dir or os.getenv("FASTEMBED_CACHE_PATH"))
            if os.getenv("FALLBACK_EMBED_LOCAL_ONLY") == "1":  # cached model only, no Hugging Face check
                kwargs["local_files_only"] = True
            model = TextEmbedding(name, **kwargs)
        except Exception as exc:  # noqa: BLE001 any failure means lexical vectors
            return None, time.monotonic() - started, f"{type(exc).__name__}: {str(exc)[:200]}"
        return cls(model), time.monotonic() - started, None

    def embed(self, texts, deadline=None):
        """Normalized float32 vectors for a prefix of texts (all of them unless the deadline passed)."""
        vectors = []
        for start in range(0, len(texts), BATCH_SIZE):
            if deadline is not None and start and time.monotonic() > deadline:
                break
            vectors.extend(self._model.embed(texts[start: start + BATCH_SIZE], batch_size=BATCH_SIZE))
        if not vectors:
            return np.zeros((0, 0), dtype=np.float32)
        return normalize(np.asarray(vectors, dtype=np.float32))


def tokens(text):
    words = [word.strip("./") for word in TOKEN_RE.findall((text or "").lower())]
    words = [word for word in words if word and word not in STOP_WORDS and len(word) > 1]
    return words + [f"{a} {b}" for a, b in zip(words, words[1:])]


class LexicalSpace:
    """TF-IDF vectors of role and job documents, restricted to the role vocabulary. Documents are token lists; idf
    comes from the role documents alone (deterministic per job)."""

    def __init__(self, role_docs):
        df = collections.Counter()
        for doc in role_docs:
            df.update(set(doc))
        n_docs = len(role_docs)
        self.vocab = {term: index for index, term in enumerate(sorted({t for doc in role_docs for t in doc}))}
        self._idf = {term: math.log((1 + n_docs) / (1 + count)) + 1 for term, count in df.items()}
        self.role_matrix = self._matrix(role_docs)

    def _matrix(self, docs):
        matrix = np.zeros((len(docs), len(self.vocab)), dtype=np.float32)
        for row, doc in enumerate(docs):
            weights = {term: (1 + math.log(count)) * self._idf.get(term, 1.0) for term, count in collections.Counter(doc).items()}
            norm = math.sqrt(sum(w * w for w in weights.values())) or 1.0
            for term, weight in weights.items():
                column = self.vocab.get(term)
                if column is not None:
                    matrix[row, column] = weight / norm
        return matrix

    def job_matrix(self, job_docs):
        return self._matrix(job_docs)


def role_doc(role):
    return (tokens(role["role_title"]) * 3 + tokens(role["description"])
            + [token for alias in role["aliases"] or [] for token in tokens(alias)] * 2)


def job_doc(title, text):
    return tokens(title) * 3 + tokens(text)
