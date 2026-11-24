import json
import os
import socket
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from langchain_core.embeddings import Embeddings

from deepheart.memory.memory import MemoryPrincipal, MemoryStore
from deepheart.memory.memory_mcp import memory_stdio_socket
from deepheart.memory.memory_vectors import MemoryVectorIndex


class _Synonyms(Embeddings):
    def __init__(self):
        self.units = []

    @staticmethod
    def _vector(text):
        text = text.lower()
        if any(word in text for word in ("automobile", "vehicle", "transport")):
            return [1.0, 0.1, 0.01]
        if any(word in text for word in ("architecture", "building")):
            return [0.01, 1.0, 0.01]
        return [0.01, 0.01, 1.0]

    def embed_documents(self, texts):
        self.units.extend(texts)
        return [self._vector(text) for text in texts]

    def embed_query(self, text):
        self.units.append(text)
        return self._vector(text)


def _rule(store, key, text, *, space, bot="", supersedes=None):
    return store.put_rule(key, text, scope="bot" if bot else "space", space_id=space, bot_id=bot,
                          verifier="operator", source_ref="synthetic:test", supersedes=supersedes)


def test_sqlite_vector_rebuild_is_scoped_concurrent_and_revision_aware(tmp_path):
    path = tmp_path / "memory.sqlite"
    old = MemoryStore(path)
    initial = _rule(old, "yard", "Leave the automobile at the north entrance.", space="alpha")
    building = _rule(old, "wing", "Repair the ancient building.", space="alpha")
    private = _rule(old, "personal", "Specific transport instruction.", space="alpha", bot="owner")
    foreign = _rule(old, "foreign", "Confidential automobile location.", space="beta")
    candidate = MemoryPrincipal("task", "reader", "alpha", True)
    old.save_candidate(candidate, "unverified", "unverified automobile idea", source_ref="candidate")
    reader = MemoryPrincipal("task", "reader", "alpha")
    assert old.search(reader, "vehicle") == []

    embedder = _Synonyms()
    index = MemoryVectorIndex(tmp_path / "memory-vectors.sqlite", embedder, 3)
    store = MemoryStore(path, vector_index=index)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(store.search, reader, "vehicle", limit=1)
        second = pool.submit(store.search, reader, "architecture", limit=1)
        assert first.result(timeout=10)[0]["id"] == initial["id"]
        assert second.result(timeout=10)[0]["id"] == building["id"]
    assert not any("Confidential" in text or "unverified" in text or "Specific transport" in text for text in embedder.units)
    assert foreign["id"] not in {item["id"] for item in store.search(reader, "vehicle")}
    owner = MemoryPrincipal("task", "owner", "alpha")
    assert private["id"] in {item["id"] for item in store.search(owner, "vehicle")}
    before = len(embedder.units)
    assert any(item["id"] == building["id"] for item in store.search(reader, "wi"))
    assert len(embedder.units) == before

    revised = _rule(store, "yard", "Leave the automobile at the south entrance.", space="alpha",
                    supersedes=initial["id"])
    reopened = MemoryStore(path, vector_index=MemoryVectorIndex(index.path, embedder, 3))
    found = reopened.search(reader, "vehicle", limit=1)
    assert found[0]["id"] == revised["id"] and found[0]["revision"] == 2
    assert len([text for text in embedder.units if "north entrance" in text]) == 1


def test_vector_ids_are_rechecked_against_current_rows_and_authority(tmp_path):
    path = tmp_path / "memory.sqlite"
    records = MemoryStore(path)
    older = _rule(records, "yard", "Initially north.", space="alpha")
    actual = _rule(records, "yard", "Currently south.", space="alpha", supersedes=older["id"])
    disallowed = _rule(records, "foreign", "Private remote placement.", space="beta")

    class OutdatedIndex:
        def candidates(self, *_):
            return [(older["id"], older["revision"]), (actual["id"], older["revision"]),
                    (disallowed["id"], disallowed["revision"])]

    visible = MemoryStore(path, vector_index=OutdatedIndex()).search(MemoryPrincipal("task", "reader", "alpha"), "vehicle")
    assert visible == []


def test_visible_literal_candidate_precedes_unrelated_semantic_results(tmp_path):
    path = tmp_path / "memory.sqlite"
    embedder = _Synonyms()
    store = MemoryStore(path, vector_index=MemoryVectorIndex(tmp_path / "vectors.sqlite", embedder, 3))
    _rule(store, "parking", "Leave the automobile at the north entrance.", space="alpha")
    writer = MemoryPrincipal("task", "writer", "alpha", True)
    reader = MemoryPrincipal("task", "reader", "alpha")
    store.save_candidate(writer, "orchid-example", "A proposed greenhouse fact", source_ref="synthetic:test")

    found = store.search(reader, "orchid-example", limit=1)
    assert [(entry["key"], entry["verified"]) for entry in found] == [("orchid-example", False)]
    assert embedder.units == []

    verified = _rule(store, "orchid-example", "A confirmed greenhouse fact", space="alpha")
    found = store.search(reader, "orchid-example", limit=1)
    assert [(entry["id"], entry["verified"]) for entry in found] == [(verified["id"], True)]


def test_local_embedding_settings_reject_a_remote_service(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPHEART_MEMORY_EMBEDDING_URL", "https://embeddings.example.com/v1")
    monkeypatch.setenv("DEEPHEART_MEMORY_EMBEDDING_MODEL", "do-not-connect")
    monkeypatch.setenv("DEEPHEART_MEMORY_EMBEDDING_DIMS", "3")
    with pytest.raises(ValueError, match="loopback"):
        MemoryVectorIndex.from_environment(tmp_path / "memory.sqlite")


@pytest.mark.skipif(os.name != "posix", reason="the scoped MCP Unix socket uses POSIX")
def test_live_local_embedding_model_can_search_through_mcp(tmp_path, monkeypatch):
    for name in ("URL", "MODEL", "DIMS"):
        value = os.getenv(f"DEEPHEART_TEST_MEMORY_EMBEDDING_{name}")
        if not value:
            pytest.skip("configure the test's local offline embedding API")
        monkeypatch.setenv(f"DEEPHEART_MEMORY_EMBEDDING_{name}", value)
    store = MemoryStore(tmp_path / "memory.sqlite")
    rule = _rule(store, "transportation", "The automobile is parked inside a covered garage.", space="local")
    _rule(store, "decor", "Paint the staircase forest green.", space="local")
    _rule(store, "outside", "Where is the vehicle stored? In an unauthorized lot.", space="other")
    principal = MemoryPrincipal("fixture", "analyst", "local")

    with TemporaryDirectory(prefix="deepheart-embed-test-") as directory:
        with memory_stdio_socket(store, principal, Path(directory), timeout=20) as address:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client, client.makefile("rb") as response:
                client.settimeout(20)
                client.connect(str(address))

                def send(message):
                    client.sendall(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")

                send({"id": 1, "method": "initialize", "params": {
                    "protocolVersion": "2025-11-25", "capabilities": {},
                    "clientInfo": {"name": "local-embedding-test", "version": "1"},
                }})
                assert json.loads(response.readline())["id"] == 1
                send({"method": "notifications/initialized"})
                send({"id": 2, "method": "tools/call", "params": {
                    "name": "memory_search", "arguments": {"query": "Where is the vehicle stored?", "limit": 1},
                }})
                result = json.loads(response.readline())["result"]
                assert not result["isError"]
                assert [entry["id"] for entry in result["structuredContent"]["result"]] == [rule["id"]]


def test_unverified_value_candidate_spam_does_not_starve_verified_semantic_hits(tmp_path):
    embedder = _Synonyms()
    store = MemoryStore(
        tmp_path / "memory.sqlite",
        vector_index=MemoryVectorIndex(tmp_path / "vectors.sqlite", embedder, 3),
    )
    verified = _rule(store, "yard-rule", "Leave the automobile at the south gate.", space="alpha")
    writer = MemoryPrincipal("spam-task", "writer", "alpha", True)
    reader = MemoryPrincipal("spam-task", "reader", "alpha")
    for i in range(5):
        store.save_candidate(writer, f"note-{i}", f"Unverified vehicle parking rumor #{i}", source_ref=f"ref:{i}")

    found = store.search(reader, "vehicle", limit=2)
    assert found[0]["id"] == verified["id"] and found[0]["verified"] is True
