"""Check the frozen sidecar and independent metric/citation boundaries."""

import unittest

from run_e2e import inputs
from e2e_scoring import verify_citations
from verify_e2e_metric import verify


class EndToEndOfflineTests(unittest.TestCase):
    def test_sidecar_has_all_baseline_cases_and_evidence_witnesses(self):
        cases, refs, priority = inputs()
        self.assertEqual(len(cases), 71)
        self.assertEqual(len(refs), 71)
        self.assertEqual(len(priority), 8)
        self.assertEqual({key for key, ref in refs.items() if ref["review_status"] == "NEEDS_REVIEW"},
                         {"V2-050", "V2-060"})

    def test_metric_population_with_explicit_filters(self):
        cases, measured = [], []
        for label, correctness, status, score in (
            ("equivalent", "correct", "EVALUATED", .9),
            ("equivalent", "incorrect", "EVALUATED", .2),
            ("different", "incorrect", "EVALUATED", .9),
            ("partial", "incorrect", "EVALUATED", .2),
            ("equivalent", "ambiguous", "EVALUATED", .9),
            ("equivalent", "correct", "NOT_EVALUATED", None),
            ("not_applicable", "correct", "NOT_APPLICABLE", None),
        ):
            cases.append({"case_id": str(len(cases)), "expected_semantic_label": label,
                          "expected_correctness_label": correctness})
            measured.append({**cases[-1], "semantic": {"status": status, "cosine": score}})
        result = verify(cases, measured, .5)
        self.assertEqual(result["eligible"], {"positive": 2, "negative": 2})
        self.assertEqual(result["matrix"], {"tp": 1, "fp": 1, "tn": 1, "fn": 1})
        self.assertEqual(sum(result["excluded"].values()), 3)

    def test_citation_document_identity_and_wrong_claim(self):
        ref = inputs()[1]["V2-028"]
        source = ref["fixture_refs"][0]
        quote = ref["citation_contract"][0]["witnesses"][0]
        doc = {"id": 123, "content_sha256": source["sha256"], "processing_key": "test"}
        citation = {"document_id": 123, "document_revision": 1, "processing_key": "test",
                    "filename": source["filename"], "quote": quote}
        row = {"documents": [doc], "actual": {"response": {"sources": [citation]}}}
        first, second = verify_citations(ref, row)
        self.assertEqual(first["status"], "SUPPORTED")
        self.assertNotEqual(second["status"], "SUPPORTED")
        citation["document_revision"] = 2
        self.assertEqual(verify_citations(ref, row)[0]["status"], "CONTRADICTED")


if __name__ == "__main__":
    unittest.main()
