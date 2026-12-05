"""Test embeddings are fixtures, not a model-quality or live-backend evaluation."""

import os
import unittest
from unittest.mock import Mock
from uuid import uuid4

from assistant_lab.memory import MemoryError, MemoryService, MemoryUnavailable
from assistant_lab.storage import PostgresStore, StorageError


class MemoryTests(unittest.TestCase):
    def service(self, raw=None):
        embedder = Mock()
        embedder.embed.return_value = [[3.0, 4.0]] if raw is None else raw
        repo = Mock()
        return MemoryService(None, embedder, "fixture-model-v1", repository=repo), embedder, repo

    def test_remember_preserves_source_owner_and_model(self):
        service, embedder, repo = self.service()
        service.remember("owner-a", "Я предпочитаю короткие ответы", "explicit-owner-note")
        embedder.embed.assert_called_once_with(["Я предпочитаю короткие ответы"])
        repo.put.assert_called_once_with("owner-a", "Я предпочитаю короткие ответы",
                                         "explicit-owner-note", "fixture-model-v1", [0.6, 0.8])

    def test_recall_embeds_question_and_enforces_scope(self):
        service, embedder, repo = self.service()
        repo.search.return_value = []
        self.assertEqual(service.recall("owner-a", "Как отвечать?", 3), [])
        repo.search.assert_called_once_with("owner-a", "fixture-model-v1", [0.6, 0.8], 3)

    def test_query_and_document_encoders_are_distinct_but_share_identity(self):
        document, query, repo = Mock(), Mock(), Mock()
        document.embed.return_value = [[1.0, 0.0]]
        query.embed.return_value = [[0.0, 1.0]]
        repo.search.return_value = []
        memory = MemoryService(None, document, "stable-revision-and-profile", repository=repo,
                               query_embedder=query)
        memory.remember("owner", "note")
        memory.recall("owner", "question")
        document.embed.assert_called_once_with(["note"])
        query.embed.assert_called_once_with(["question"])
        self.assertEqual(repo.put.call_args.args[3], repo.search.call_args.args[1])

    def test_presence_check_is_scoped_to_owner_and_embedding_identity(self):
        service, embedder, repo = self.service()
        repo.has_notes.return_value = True
        self.assertTrue(service.has_notes("owner-a"))
        repo.has_notes.assert_called_once_with("owner-a", "fixture-model-v1")
        embedder.embed.assert_not_called()

    def test_missing_backend_never_writes_or_fabricates_vectors(self):
        repository = Mock()
        service = MemoryService(None, None, "configured-model", repository=repository)
        with self.assertRaises(MemoryUnavailable):
            service.remember("owner", "note")
        with self.assertRaises(MemoryUnavailable):
            service.recall("owner", "question")
        repository.put.assert_not_called()
        repository.search.assert_not_called()

    def test_bad_vectors_never_reach_repository(self):
        for raw in ([], [[0, 0]], [[True, 1]], [[float("nan"), 1]], [[float("inf")]],
                    [[10**400]], [[1]] * 2, [[1] * 4097], ["not-vector"]):
            with self.subTest(raw_type=type(raw).__name__):
                service, _, repo = self.service(raw)
                with self.assertRaises(MemoryError):
                    service.remember("owner", "note")
                repo.put.assert_not_called()

    def test_input_limits_reject_before_embedding(self):
        service, embedder, _ = self.service()
        for action in (lambda: service.remember("owner", "x" * 16_385),
                       lambda: service.recall("owner", "x" * 8193),
                       lambda: service.recall("owner", "question", True)):
            with self.assertRaises((StorageError, MemoryError)):
                action()
        embedder.embed.assert_not_called()

    def test_backend_exception_is_sanitized(self):
        service, embedder, repo = self.service()
        embedder.embed.side_effect = RuntimeError("token=SECRET")
        with self.assertRaises(MemoryUnavailable) as caught:
            service.recall("owner", "question")
        self.assertNotIn("SECRET", str(caught.exception))
        repo.search.assert_not_called()


@unittest.skipUnless(os.environ.get("ASSISTANT_TEST_DATABASE_URL"),
                     "Set ASSISTANT_TEST_DATABASE_URL for PostgreSQL + pgvector")
class VectorIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.store = PostgresStore(os.environ["ASSISTANT_TEST_DATABASE_URL"])
        self.store.initialize_schema()
        self.owner = "vector-test-" + str(uuid4())
        self.other_owner = "vector-test-" + str(uuid4())

    def tearDown(self):
        with self.store.connection() as conn:
            conn.execute("DELETE FROM assistant_lab.memories WHERE owner_id=ANY(%s)",
                         ([self.owner, self.other_owner],))

    def test_real_cosine_search_and_scope_after_reopening(self):
        embedder = Mock()
        embedder.embed.side_effect = [[[1.0, 0.0]], [[0.0, 1.0]], [[1.0, 0.0]]]
        memory = MemoryService(self.store, embedder, "fixture-v1")
        wanted = memory.remember(self.owner, "matching note", "test-fixture")
        memory.remember(self.owner, "unrelated note", "test-fixture")
        memory.remember(self.other_owner, "private other note", "test-fixture")
        # Another model and dimension must not leak into or break this query.
        other = Mock()
        other.embed.return_value = [[1.0, 0.0, 0.0]]
        MemoryService(self.store, other, "fixture-v2").remember(self.owner, "other model")
        reopened = PostgresStore(os.environ["ASSISTANT_TEST_DATABASE_URL"])
        query = Mock()
        query.embed.return_value = [[0.99, 0.01]]
        results = MemoryService(reopened, query, "fixture-v1").recall(self.owner, "fixture question")
        self.assertEqual(results[0].item.id, wanted.id)
        self.assertGreater(results[0].score, 0.99)
        self.assertEqual({hit.item.text for hit in results}, {"matching note", "unrelated note"})
        self.assertTrue(all(hit.item.owner_id == self.owner for hit in results))


if __name__ == "__main__":
    unittest.main()
