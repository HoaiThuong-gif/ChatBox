"""Deterministic routing, scope and calculation regression probes."""

import unittest
from unittest.mock import patch

import run_baseline  # Configure repo imports like other test runners.
from app.models.chat import DocumentSource
from app.services.document_comparison import comparison_for, literal_calculation, scoped_candidates
from app.services.document_service import explicit_evidence_scope, verify_evidence
from app.services.ollama_service import OllamaService
from app.services.source_router import route_parts


class GroundingTests(unittest.TestCase):
    def test_closed_arithmetic(self):
        self.assertEqual(literal_calculation("Hai cộng ba bằng bao nhiêu?"), "5.")
        self.assertEqual(literal_calculation("2,25 + 1,15?"), "3.40.")
        self.assertIsNone(literal_calculation("5 GB + 2 MB?"))
        self.assertIsNone(literal_calculation("5 + phí dịch vụ?"))

    def test_routing_retains_private_and_selected_scope(self):
        service = OllamaService()
        with patch.object(service, "_chat", side_effect=AssertionError("unexpected model call")):
            self.assertEqual(route_parts(service, ["Thủ đô của Canada là gì?"], "auto", False), ["general"])
            self.assertEqual(route_parts(service, ["Thủ đô của Canada là gì?"], "selected", False), ["memory"])
            self.assertEqual(route_parts(service, ["Theo hồ sơ, mã PT-171 là gì?"], "normal", False), ["memory"])

    def test_time_and_year_match_required_scope(self):
        source = DocumentSource(filename="rates.md", excerpt="Năm 2025, mức phí là 8 đồng.")
        self.assertFalse(explicit_evidence_scope("Năm 2026 mức phí là bao nhiêu?", source, "Mức phí là 8 đồng."))
        source = source.model_copy(update={"excerpt": "Năm 2026, mức phí là 8 đồng."})
        self.assertTrue(explicit_evidence_scope("Năm 2026 mức phí là bao nhiêu?", source, "Mức phí là 8 đồng."))
        self.assertFalse(explicit_evidence_scope("Mở đến 20:00 ngày nào?", source, "Đóng cửa vào ngày lễ."))

    def test_selected_quote_must_exist_and_match_entity(self):
        service = OllamaService()
        candidates = [
            DocumentSource(filename="rules.md", excerpt="Trạm Mía giữ dữ liệu trong 15 ngày."),
            DocumentSource(filename="rules.md", excerpt="Trạm Gỗ giữ dữ liệu trong 13 ngày."),
        ]
        with patch.object(service,"select_evidence",return_value='{"quotes":[{"source":2,"quote":"Trạm Gỗ giữ dữ liệu trong 13 ngày."}]}'):
            self.assertIsNone(verify_evidence("Trạm Mía giữ dữ liệu bao nhiêu ngày?", candidates, service, with_context=True))
            self.assertIsNone(verify_evidence("Trạm Bấc giữ dữ liệu bao nhiêu ngày?", candidates, service, with_context=True))
        with patch.object(service,"select_evidence",return_value='{"quotes":[{"source":1,"quote":"Trạm Mía giữ dữ liệu trong 16 ngày."}]}'):
            self.assertIsNone(verify_evidence("Trạm Mía giữ dữ liệu bao nhiêu ngày?", candidates, service, with_context=True))
        code_source = DocumentSource(filename="rooms.md", excerpt="Phòng B821 có 62 máy.")
        with patch.object(service, "select_evidence", return_value='{"quotes":[{"source":1,"quote":"Phòng B821 có 62 máy."}]}'):
            self.assertIsNotNone(verify_evidence("Phòng B821 có bao nhiêu máy?", [code_source], service, with_context=True))

    def test_comparison_preserves_accents_when_folded_name_collides(self):
        plan = comparison_for("Tổng dung lượng RAM của máy chủ Mây và Đá là bao nhiêu?")
        sources = [DocumentSource(filename="fleet.md", excerpt=text) for text in (
            "Máy chủ Mây có 8 GB RAM.", "Máy chủ Đá có 16 GB RAM.", "Máy chủ đã nâng lên 64 GB RAM.")]
        self.assertEqual(scoped_candidates(plan,0,sources),[sources[0]])
        self.assertEqual(scoped_candidates(plan,1,sources),[sources[1]])


if __name__ == "__main__":
    unittest.main()
