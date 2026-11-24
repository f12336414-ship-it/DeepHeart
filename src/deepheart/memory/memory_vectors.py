"""A rebuildable LangGraph vector index for already-authorized memory rows."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from filelock import FileLock
from langchain_core.embeddings import Embeddings
from langgraph.store.base import PutOp, SearchOp

if TYPE_CHECKING:
    from langgraph.store.sqlite import SqliteStore

Scope = tuple[str, str, str]
MemoryRow = Mapping[str, str | int]
LoadRows = Callable[[Scope, int, int], Sequence[MemoryRow]]
EMBEDDING_ENV = ("DEEPHEART_MEMORY_EMBEDDING_URL", "DEEPHEART_MEMORY_EMBEDDING_MODEL", "DEEPHEART_MEMORY_EMBEDDING_DIMS")
_BATCH = 32


def _namespace(scope: Scope) -> tuple[str, ...]:
    kind, space, bot = scope
    owners = tuple(hashlib.sha256(value.encode()).hexdigest() for value in (space, bot) if value)
    return ("memory", kind, *owners)


class MemoryVectorIndex:
    """Index known current documents and return ranked row IDs, never authoritative records."""

    def __init__(self, path: Path, embeddings: Embeddings, dimensions: int) -> None:
        self.path = path
        self.embeddings = embeddings
        self.dimensions = dimensions

    @classmethod
    def from_environment(cls, memory_path: Path) -> MemoryVectorIndex | None:
        raw = os.getenv("DEEPHEART_MEMORY_EMBEDDING_URL")
        if not raw:
            return None
        url = urlsplit(raw)
        if (url.scheme != "http" or url.hostname not in {"127.0.0.1", "::1"} or not url.port
                or url.username is not None or url.password is not None or url.query or url.fragment):
            raise ValueError("Memory embeddings require an explicit HTTP loopback API URL")
        model = os.getenv("DEEPHEART_MEMORY_EMBEDDING_MODEL", "")
        dimensions = int(os.getenv("DEEPHEART_MEMORY_EMBEDDING_DIMS", "0"))
        if not model.strip() or not 1 <= dimensions <= 8192:
            raise ValueError("Configure a local memory embedding model and its dimensions")
        from langchain_openai import OpenAIEmbeddings
        from openai import DefaultAsyncHttpxClient, DefaultHttpxClient

        embeddings = OpenAIEmbeddings(
            model=model,
            base_url=url.geturl(),
            api_key="deepheart-local-embedding",
            timeout=10,
            max_retries=0,
            check_embedding_ctx_length=False,
            http_client=DefaultHttpxClient(trust_env=False, follow_redirects=False),
            http_async_client=DefaultAsyncHttpxClient(trust_env=False, follow_redirects=False),
        )
        fingerprint = hashlib.sha256(f"fastbot-memory:v1\0{url.geturl()}\0{model}\0{dimensions}".encode()).hexdigest()
        path = memory_path.with_name(f"{memory_path.name}.vectors-{fingerprint[:20]}.sqlite")
        return cls(path, embeddings, dimensions)

    def candidates(self, scopes: Sequence[Scope], query: str, limit: int, load_rows: LoadRows) -> list[tuple[int, int]]:
        from langgraph.store.sqlite import SqliteStore

        with FileLock(self.path.with_suffix(".lock"), timeout=10):
            with SqliteStore.from_conn_string(str(self.path), index={
                "dims": self.dimensions,
                "embed": self.embeddings,
                "fields": ["text"],
            }) as store:
                namespaces = []
                for scope in scopes:
                    namespace = _namespace(scope)
                    self._sync(store, namespace, scope, load_rows)
                    namespaces.append(namespace)
                results = store.batch(SearchOp(namespace, limit=limit, query=query) for namespace in namespaces)
        scored = [item for batch in results for item in batch if item.score is not None]
        ranked = sorted(scored, key=lambda item: (item.score, item.value["id"]), reverse=True)
        return list(dict.fromkeys((item.value["id"], item.value["revision"]) for item in ranked))[:limit]

    @staticmethod
    def _sync(store: SqliteStore, namespace: tuple[str, ...], scope: Scope, load_rows: LoadRows) -> None:
        checkpoint = ("checkpoint", *namespace[1:])
        saved = store.get(checkpoint, "latest")
        cursor = saved.value["id"] if saved is not None else 0
        # The canonical journal gives each revision a new row ID. A stable key
        # replaces the old projection even if several revisions were skipped.
        while rows := load_rows(scope, cursor, _BATCH):
            operations = []
            for row in rows:
                key = hashlib.sha256(str(row["key"]).encode()).hexdigest()
                operations.append(PutOp(namespace, key, {
                    "id": row["id"], "revision": row["revision"], "text": f"{row['key']}\n{row['value']}",
                }))
            cursor = rows[-1]["id"]
            operations.append(PutOp(checkpoint, "latest", {"id": cursor}, index=False))
            store.batch(operations)
