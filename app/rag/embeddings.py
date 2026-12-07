import asyncio
import hashlib
import math
import re
from typing import Any, Protocol

EMBEDDING_DIM = 384  # must match vector(384) in migrations/001_init.sql


class Embedder(Protocol):
    dim: int

    async def embed_passages(self, texts: list[str]) -> list[list[float]]: ...

    async def embed_query(self, text: str) -> list[float]: ...


class FastEmbedEmbedder:
    """Local, free embeddings (bge-small, 384 dims) via fastembed/ONNX. Runs on CPU in a worker thread."""

    dim = EMBEDDING_DIM

    def __init__(self, model_name: str, threads: int | None = 1, batch_size: int = 4) -> None:
        # One ONNX thread by default: on small cloud instances (e.g. 0.1 vCPU) many threads fight over the
        # CPU quota and embedding becomes ~10x slower. None = one thread per core.
        self.model_name = model_name
        self.threads = threads
        # Small batches cap peak memory: one batch of 20+ chunks of up to 512 tokens pushed a 512 MB instance
        # over its limit. Speed is about the same, since the CPU is the bottleneck either way.
        self.batch_size = batch_size
        self._model: Any = None
        self._lock = asyncio.Lock()

    async def _get(self) -> Any:
        async with self._lock:
            if self._model is None:
                from fastembed import TextEmbedding  # heavy import, load lazily

                self._model = await asyncio.to_thread(TextEmbedding, self.model_name, threads=self.threads)
        return self._model

    async def warm_up(self) -> None:
        await self._get()

    async def embed_passages(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        model = await self._get()
        return await asyncio.to_thread(
            lambda: [v.tolist() for v in model.passage_embed(texts, batch_size=self.batch_size)]
        )

    async def embed_query(self, text: str) -> list[float]:
        model = await self._get()
        return await asyncio.to_thread(lambda: next(iter(model.query_embed(text))).tolist())


class HashEmbedder:
    """Deterministic bag-of-words embedder for tests: shared words give similar vectors."""

    dim = EMBEDDING_DIM

    @staticmethod
    def _vec(text: str) -> list[float]:
        v = [0.0] * EMBEDDING_DIM
        for word in re.findall(r"[a-z0-9]+", text.lower()):
            h = int.from_bytes(hashlib.sha256(word.encode()).digest()[:4], "big")
            v[h % EMBEDDING_DIM] += 1.0
        norm = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / norm for x in v]

    async def embed_passages(self, texts: list[str]) -> list[list[float]]:
        return [self._vec(t) for t in texts]

    async def embed_query(self, text: str) -> list[float]:
        return self._vec(text)


def to_pgvector(v: list[float]) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in v) + "]"
