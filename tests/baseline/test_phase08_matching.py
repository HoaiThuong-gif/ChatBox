"""Regression coverage for unit-backed comparison candidate matching."""

import unittest
from unittest.mock import patch

from run_baseline import ROOT  # Set the same import path as the HTTP verifiers.
from app.models.chat import DocumentSource
from app.services.document_comparison import comparison_for, scoped_candidates
from app.services.ollama_service import OllamaService
from app.services.semantic_search import fuse


class CapacityMatching(unittest.TestCase):
    def test_capacity_unit_can_express_descriptor(self):
        plan = comparison_for("Tổng dung lượng bộ nhớ của trạm Sồi và trạm Dẻ là bao nhiêu?")
        first = DocumentSource(filename="tram.md", excerpt="Trạm Sồi có bộ nhớ 8 GB.")
        second = DocumentSource(filename="tram.md", excerpt="Trạm Dẻ có bộ nhớ 16 GB.")
        self.assertEqual(scoped_candidates(plan, 0, [first, second]), [first])
        self.assertEqual(scoped_candidates(plan, 1, [first, second]), [second])

    def test_distance_wrong_metric_or_unstated_condition_cannot_relax(self):
        plan = comparison_for("Tổng dung lượng ổ đĩa khả dụng của trạm Sồi và trạm Dẻ là bao nhiêu?")
        candidates = [DocumentSource(filename="tram.md", excerpt=excerpt) for excerpt in (
            "Trạm Sồi có ổ đĩa 8 GB.",
            "Trạm Sồi có bộ nhớ khả dụng 8 GB.",
            "Trạm Sồi đi 8 km để lấy ổ đĩa khả dụng.",
            "Trạm Sồi có ổ đĩa khả dụng 8 GB và bộ nhớ 16 GB.",
            "Trạm Dẻ có ổ đĩa khả dụng 16 GB.",
        )]
        self.assertEqual(scoped_candidates(plan, 0, candidates), [])

    def test_short_second_entity_allows_shared_entity_type(self):
        plan = comparison_for("Tổng dung lượng bộ nhớ của trạm Sồi và Dẻ là bao nhiêu?")
        second = DocumentSource(filename="tram.md", excerpt="Trạm Dẻ có bộ nhớ 16 GB.")
        ambiguous = DocumentSource(filename="tram.md", context="Trạm Dẻ", excerpt="Trạm Sồi có bộ nhớ 8 GB.")
        mixed = DocumentSource(filename="tram.md", excerpt="Dẻ kiểm tra bộ nhớ 8 GB của Sồi.")
        self.assertEqual(scoped_candidates(plan, 1, [second, ambiguous, mixed]), [second])

    def test_malformed_classification_falls_back_to_empty_labels(self):
        service = OllamaService()
        with patch.object(service, "_chat", return_value="not JSON"):
            labels = service.classify_document("synthetic.md", "Máy chủ có bộ nhớ.")
        self.assertEqual({key: labels[key] for key in ("domain", "topics", "document_type", "keywords")},
                         {"domain": None, "topics": [], "document_type": None, "keywords": []})
        self.assertEqual(labels["classification_status"], "malformed")
        row = {"chunk_id": 1, "text": "Máy chủ có bộ nhớ.", "similarity": 0.8}
        self.assertEqual(fuse([row], [row], {"may", "chu"})[0]["chunk_id"], 1)


if __name__ == "__main__":
    unittest.main()
