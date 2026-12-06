"""Opt-in real embedding model + pgvector test; never invokes chat generation.

Run only against an explicitly prepared local profile with
ASSISTANT_EMBEDDING_LIVE_TESTS=1. It creates unique test owners and removes only
their notes. Backend availability and retrieval quality are not mocked here.
"""
from __future__ import annotations

import os
from pathlib import Path
import unittest
from uuid import uuid4

from assistant_lab.gateway import GatewayEmbedder
from assistant_lab.memory import MemoryService, MemoryUnavailable
from assistant_lab.runtime import RuntimeConfig
from assistant_lab.storage import PostgresStore


@unittest.skipUnless(os.environ.get("ASSISTANT_EMBEDDING_LIVE_TESTS") == "1",
                     "Set ASSISTANT_EMBEDDING_LIVE_TESTS=1 for the real local embedding backend and pgvector")
class LiveEmbeddingTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1]
        env_file = os.environ.get("ASSISTANT_EMBEDDING_TEST_ENV")
        self.config = RuntimeConfig.read(root, Path(env_file) if env_file else None)
        self.assertEqual(self.config.values.get("ASSISTANT_EMBEDDING_PROFILE"), "embeddinggemma2")
        self.alias = self.config.values["ASSISTANT_EMBEDDING_MODEL"]
        self.identity = self.config.values["ASSISTANT_EMBEDDING_ID"]
        self.owner = "live-embedding-test-" + str(uuid4())
        self.other_owner = "live-embedding-test-" + str(uuid4())
        self.store = self.config.store()
        self.store.initialize_schema()
        self.records = []
        self.gateway = self.config.gateway(task_id="live-embedding-test-" + str(uuid4()),
                                           recorder=self.records.append)
        self.addCleanup(self.cleanup_notes)

    def cleanup_notes(self):
        with self.store.connection() as conn:
            conn.execute("DELETE FROM assistant_lab.memories WHERE owner_id=ANY(%s)",
                         ([self.owner, self.other_owner],))

    def memory(self, store):
        return MemoryService(store, GatewayEmbedder(self.gateway, self.alias, profile="embeddinggemma2"),
                             self.identity, query_embedder=GatewayEmbedder(
                                 self.gateway, self.alias, profile="embeddinggemma2", input_type="query"))

    def test_real_model_vectors_retrieval_after_reconnect_and_owner_isolation(self):
        memory = self.memory(self.store)
        wanted = memory.remember(self.owner, "Мой учебный проект написан на Java и собирается с помощью Maven.",
                                 source="live-test-fixture")
        other = memory.remember(self.owner, "Я люблю готовить рис с овощами на ужин.",
                                source="live-test-fixture")
        hidden = memory.remember(self.other_owner, "В моём учебном Java-проекте сборка выполняется через Gradle.",
                                 source="live-test-fixture")
        # Use a new connection/store object. The vectors must come from the DB,
        # not a cached Python list or an in-memory repository.
        reopened = PostgresStore(self.config.values["ASSISTANT_DATABASE_URL"])
        hits = self.memory(reopened).recall(self.owner, "Каким инструментом собирается мой проект на Java?", limit=5)
        self.assertTrue(hits)
        self.assertEqual(hits[0].item.id, wanted.id)
        self.assertEqual({hit.item.id for hit in hits}, {wanted.id, other.id})
        self.assertNotIn(hidden.id, {hit.item.id for hit in hits})
        self.assertTrue(all(hit.item.owner_id == self.owner and hit.item.model_id == self.identity for hit in hits))
        self.assertTrue(all(hit.item.dimensions == 768 for hit in hits))
        with reopened.connection() as conn:
            rows = conn.execute("SELECT dimensions,public.vector_dims(embedding) AS actual_dimensions "
                                "FROM assistant_lab.memories WHERE owner_id=%s", (self.owner,)).fetchall()
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row["dimensions"] == row["actual_dimensions"] == 768 for row in rows))
        self.assertEqual(len(self.records), 4)
        self.assertTrue(all(row["purpose"] == "embedding" and row["usage_known"] is True
                            and row["total_tokens"] > 0 for row in self.records))

    def test_oversized_note_is_rejected_without_embedding_request_or_partial_write(self):
        with self.assertRaises(MemoryUnavailable):
            self.memory(self.store).remember(self.owner, "x" * 8192, source="live-test-fixture")
        self.assertEqual(self.records, [])
        with self.store.connection() as conn:
            row = conn.execute("SELECT count(*) AS count FROM assistant_lab.memories WHERE owner_id=%s",
                               (self.owner,)).fetchone()
        self.assertEqual(row["count"], 0)


if __name__ == "__main__":
    unittest.main()
