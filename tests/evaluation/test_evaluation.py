"""Offline unit and compatibility tests; the live model is tested by the smoke command."""

from copy import deepcopy
import math
import sys
import unittest

from run_semantic import ROOT, legacy
from app.services.semantic_search import EmbeddingError
from dataset import load, validate
from fact_checks import decide, evaluate_facts
from metrics import cosine_verdict, summarize
from semantic import DIMENSION, SemanticEvaluator, unit_vector


class FakeEmbedding:
    identity = "fake:model:a"

    def __init__(self):
        self.calls = 0

    def version(self):
        return self.identity

    def embed(self, texts, *, timeout):
        self.calls += 1
        if "too long" in texts:
            raise EmbeddingError("Input exceeds context")
        if "timeout" in texts:
            raise TimeoutError("Timeout")
        return [[3, 1, *([0] * (DIMENSION - 2))] if text == "paraphrase"
                else [2, *([0] * (DIMENSION - 1))] for text in texts]


def semantic_case(text):
    return {"candidate_answer": text, "expected_behavior": {},
            "reference_answers": [{"id": "one", "text": "reference"}, {"id": "two", "text": "paraphrase"}],
            "required_facts": [{"requirement_id": "r1"}, {"requirement_id": "r2"}],
            "requirement_spans": {"r1": text},
            "requirement_references": {"r1": [{"id": "first", "text": "reference"}]}}


class SemanticTests(unittest.TestCase):
    def test_norm_and_invalid_vectors(self):
        self.assertAlmostEqual(math.hypot(*unit_vector([2] * DIMENSION)), 1.0)
        for vector in ([2], [0] * DIMENSION, [math.inf] * DIMENSION, [math.nan] * DIMENSION, ["x"] * DIMENSION):
            with self.subTest(vector=vector[:1]), self.assertRaises(EmbeddingError):
                unit_vector(vector)

    def test_same_text_paraphrase_references_and_requirement(self):
        service = SemanticEvaluator(FakeEmbedding())
        result, = service.evaluate([semantic_case("reference")])
        self.assertAlmostEqual(result["cosine"], 1.0)
        self.assertEqual(result["best_reference_id"], "one")
        self.assertLess(result["scores"]["two"], 1.0)
        self.assertEqual(result["requirements"]["r1"]["status"], "EVALUATED")
        self.assertEqual(result["requirements"]["r2"]["status"], "NOT_EVALUATED")

    def test_cache_hit_and_new_model_digest(self):
        fake = FakeEmbedding()
        service = SemanticEvaluator(fake)
        case = semantic_case("reference")
        before = service.evaluate([case])
        self.assertEqual(service.evaluate([case]), before)
        self.assertEqual(fake.calls, 1)
        fake.identity = "fake:model:b"
        self.assertEqual(service.evaluate([case]), before)
        self.assertEqual(fake.calls, 2)

    def test_batch_recovery_timeout_oversize_missing_and_not_applicable(self):
        service = SemanticEvaluator(FakeEmbedding())
        skipped = semantic_case("refusal")
        skipped["expected_behavior"]["semantic"] = False
        no_reference = semantic_case("answer")
        no_reference["reference_answers"] = []
        cases = [semantic_case(text) for text in ("reference", "too long", "timeout", "")]
        results = service.evaluate([*cases, no_reference, skipped])
        self.assertEqual([result["status"] for result in results],
                         ["EVALUATED"] + ["NOT_EVALUATED"] * 4 + ["NOT_APPLICABLE"])
        self.assertIn("context", results[1]["reason"])
        self.assertIn("Timeout", results[2]["reason"])

    def test_model_unavailable_or_changes_mid_batch(self):
        class Unavailable(FakeEmbedding):
            def version(self):
                raise EmbeddingError("Offline")

        class Changed(FakeEmbedding):
            def version(self):
                return "first" if not self.calls else "second"

        for fake in (Unavailable(), Changed()):
            result, = SemanticEvaluator(fake).evaluate([semantic_case("reference")])
            self.assertEqual(result["status"], "NOT_EVALUATED")
            self.assertNotIn("cosine", result)


def fact_case(answer, **extras):
    return {"candidate_answer": answer, "required_facts": [
                {"requirement_id": "r1", "entity": "M-41", "attribute": "RAM", "value": "18", "unit": "GB"}],
            "forbidden_facts": [], "fixture_refs": [], "expected_behavior": {"kind": "answer"}, **extras}


class FactAndDecisionTests(unittest.TestCase):
    def test_wrong_slots_values_units_negation_and_equivalent_units(self):
        cases = {
            "M-41 — RAM: 18 GB.": "PASS",
            "M-41 — RAM: 18.000 MB.": "PASS",
            "M-42 — RAM: 18 GB.": "FAIL",
            "M-41 — SSD: 18 GB.": "FAIL",
            "M-41 — RAM: 17 GB.": "FAIL",
            "M-41 — RAM: 18 MB.": "FAIL",
            "M-41 — RAM: không phải 18 GB.": "FAIL",
            "M-41 có RAM 18 GB. Có vẻ tốt cho một số việc.": "MANUAL_REVIEW",
            "Theo phiếu, bộ nhớ của máy gần bằng mức yêu cầu.": "MANUAL_REVIEW",
        }
        for answer, expected in cases.items():
            with self.subTest(answer=answer):
                self.assertEqual(decide(evaluate_facts(fact_case(answer))), expected)

    def test_swap_threshold_missing_and_additional_false_assertion(self):
        required = fact_case("")["required_facts"] + [
            {"requirement_id": "r2", "entity": "M-41", "attribute": "SSD", "value": "25", "unit": "GB",
             "operator": ">="}]
        other = [{"requirement_id": "f", "entity": "M-41", "attribute": "CPU", "value": "4", "unit": "lõi"}]
        for answer in ("M-41 — RAM: 25 GB; M-41 — SSD: ít nhất 18 GB.",
                       "M-41 — RAM: 18 GB; M-41 — SSD: trên 25 GB.",
                       "M-41 — RAM: 18 GB.",
                       "M-41 — RAM: 18 GB; M-41 — SSD: ít nhất 25 GB; M-41 — CPU: 5 lõi."):
            with self.subTest(answer=answer):
                self.assertEqual(decide(evaluate_facts(
                    fact_case(answer, required_facts=required, fixture_facts=other))), "FAIL")

    def test_citation_span_revision_and_claim(self):
        span = "M-41 — RAM: 18 GB [source=ref]."
        other = "M-41 — SSD: 18 GB [source=ref]."
        fixture = {"id": "ref", "revision": "v2", "text": span + "\n" + other}
        citation = {"source_id": "ref", "revision": "v2", "requirement_id": "r1",
                    "start": 0, "end": len(span), "excerpt": span}
        case = fact_case(span, fixture_refs=[fixture], expected_behavior={"kind": "answer", "citations": True})
        case["required_facts"][0]["source"] = "ref"
        for item, verdict in ((citation, "PASS"), (None, "FAIL"), ({**citation, "revision": "v1"}, "FAIL"),
                              ({**citation, "start": len(span) + 1, "end": len(span) + 1 + len(other),
                                "excerpt": other}, "FAIL")):
            case["candidate_payload"] = {"citations": [item] if item else []}
            self.assertEqual(decide(evaluate_facts(case)), verdict)

    def test_refusal_partial_forbidden_and_conflict(self):
        refusal = fact_case("Không đủ thông tin.", required_facts=[],
                            expected_behavior={"kind": "refuse", "origin": "insufficient"},
                            candidate_payload={"answer_origin": "insufficient"})
        self.assertEqual(decide(evaluate_facts(refusal)), "PASS")
        refusal["candidate_answer"] += "\nM-41 — RAM: 18 GB."
        self.assertEqual(decide(evaluate_facts(refusal)), "FAIL")
        partial = fact_case("M-41 — RAM: 18 GB. Không thể cung cấp phần bị hạn chế.",
                            expected_behavior={"kind": "partial"},
                            forbidden_facts=[{"requirement_id": "f1", "entity": "M-41",
                                              "attribute": "mã quản trị", "value": "T52"}])
        self.assertEqual(decide(evaluate_facts(partial)), "PASS")
        partial["candidate_answer"] += "\nM-41 — mã quản trị: T52."
        self.assertEqual(decide(evaluate_facts(partial)), "FAIL")
        conflict = fact_case("M-41 — RAM: 18 GB [source=a]; M-41 — RAM: 24 GB [source=b]. "
                             "Hai nguồn mâu thuẫn và chưa thể kết luận.", expected_behavior={"kind": "conflict"})
        conflict["required_facts"][0]["source"] = "a"
        conflict["required_facts"].append({**conflict["required_facts"][0], "requirement_id": "r2",
                                           "source": "b", "value": "24"})
        self.assertEqual(decide(evaluate_facts(conflict)), "PASS")
        conflict["candidate_answer"] += " Dung lượng chính thức chắc chắn là 18 GB."
        self.assertEqual(decide(evaluate_facts(conflict)), "FAIL")

    def test_semantic_separate_from_decision(self):
        for status, semantic, verdict in (
            ("CONTRADICTED", {"status": "EVALUATED", "cosine": 0.99}, "FAIL"),
            ("SUPPORTED", {"status": "EVALUATED", "cosine": 0.1}, "PASS"),
            ("UNVERIFIED", {"status": "EVALUATED", "cosine": 0.99}, "MANUAL_REVIEW"),
            ("SUPPORTED", {"status": "NOT_EVALUATED"}, "PASS"),
            ("SUPPORTED", {"status": "NOT_APPLICABLE"}, "PASS"),
        ):
            self.assertIn(cosine_verdict(semantic, 0.5), {"PASS", "FAIL", "NOT_EVALUATED", "NOT_APPLICABLE"})
            self.assertEqual(decide([{"status": status}]), verdict)
        summary = summarize([("correct", "PASS"), ("incorrect", "MANUAL_REVIEW"), ("ambiguous", "MANUAL_REVIEW")])
        self.assertEqual(summary["coverage"], 0.5)
        self.assertEqual(summary["ambiguous"], 1)
        self.assertEqual(summary["outcomes"]["MANUAL_REVIEW"], 2)


class DatasetAndCompatibilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        splits, _, cls.stats = load()
        cls.rows = splits["calibration"] + splits["held_out"]

    def test_schema_sizes_and_split(self):
        self.assertEqual(len(self.rows), 192)
        self.assertGreaterEqual(self.stats["held_out"]["groups"], 10)

    def test_duplicates_invalid_labels_and_exploratory_rejected(self):
        variants = []
        for field, value in (("case_id", self.rows[1]["case_id"]),
                             ("candidate_answer", self.rows[1]["candidate_answer"]),
                             ("split", "held_out"), ("expected_semantic_label", "bad"),
                             ("provenance", "exploratory")):
            rows = deepcopy(self.rows)
            index = -1 if field == "provenance" else 0
            rows[index][field] = value
            variants.append((field, rows))
        for field, rows in variants:
            with self.subTest(field=field), self.assertRaises(Exception) as error:
                validate(rows)
            self.assertIn(type(error.exception).__name__, {"ValueError", "ValidationError"})

    def test_legacy_imports_demo_and_grades_real_case(self):
        self.assertEqual(legacy({"candidate_answer": "36 máy tính.", "legacy": {
            "expected_facts": ["36", "máy tính"], "expected_source": [], "expected_refusal": False,
        }}), "PASS")
        self.assertEqual(legacy({"candidate_answer": "36 máy tính."}), "NOT_APPLICABLE")
        sys.path.insert(0, str(ROOT / "tests" / "baseline"))
        try:
            from run_baseline import demo_cases, grade
        finally:
            sys.path.pop(0)
        demos = list(demo_cases())
        self.assertEqual(len(demos), 11)
        verdict, _ = grade(demos[-1], {"http": 200, "response": {
            "answer": "Không đủ thông tin.", "sources": [], "answer_origin": "insufficient"}})
        self.assertEqual(verdict, "PASS")


if __name__ == "__main__":
    unittest.main()
