"""Deterministic Query Analysis and mocked Qwen failure regression."""

import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.services.conversation_context import (
    evidence_questions, interpret, preserved_atoms, previous_intent, replace_reference, shared_scope_terms,
)
from app.services.document_comparison import comparison_for
from app.services.ollama_service import OllamaError, OllamaService


class QueryAnalysisTests(unittest.TestCase):
    def setUp(self):
        self.repo = Mock()
        self.repo.recent_context.return_value = []
        self.ollama = Mock(spec=OllamaService)

    def test_independent_and_shared_tail(self):
        cases = {
            "Học phí và thời hạn đăng ký là gì?": ["Học phí là gì?", "thời hạn đăng ký là gì?"],
            "Ai phụ trách và ở đâu?": ["Ai phụ trách", "ở đâu"],
            "Điều kiện, quyền lợi và thời hạn?": ["Điều kiện?", "quyền lợi?", "thời hạn?"],
            "Học phí là bao nhiêu?; Khi nào đăng ký?": ["Học phí là bao nhiêu?", "Khi nào đăng ký?"],
            'Học phí là bao nhiêu? "Đỏ và Lam" ở đâu?': ["Học phí là bao nhiêu?", '"Đỏ và Lam" ở đâu?'],
            "Mức tối thiểu và mã chương trình Ánh Dương là gì": [
                "Mức tối thiểu của chương trình Ánh Dương là gì", "mã chương trình Ánh Dương là gì"
            ],
            "Học phí và thời hạn đăng ký của lớp Lam là gì?": [
                "Học phí của lớp Lam là gì?", "thời hạn đăng ký của lớp Lam là gì?"
            ],
            "Học phí của lớp Lam và của lớp Đỏ là bao nhiêu?": [
                "Học phí của lớp Lam là bao nhiêu?", "Học phí của lớp Đỏ là bao nhiêu?"
            ],
        }
        for question, parts in cases.items():
            with self.subTest(question=question):
                intent = interpret(self.repo, self.ollama, 1, question, 1)
                self.assertEqual(intent.question, question)
                self.assertEqual(intent.requirements, parts)
        self.ollama.interpret_question.assert_not_called()

    def test_keep_operands_and_constraints_together(self):
        for question in (
            "Tính tổng học phí của lớp Lam và lớp Đỏ.",
            "Học phí năm 2025 và 2026 khác nhau thế nào?",
            "Hạn đăng ký của “Nhà và Vườn” là khi nào?",
            "Nếu nộp trước 12/05 và không có 2 GB dữ liệu, học phí là bao nhiêu?",
            "Năm 2026 mức phí tối thiểu của X-42 là bao nhiêu?",
        ):
            with self.subTest(question=question):
                self.assertEqual(evidence_questions(question), [question])
        plan = comparison_for("Tổng số ghế của lớp Lam và lớp Đỏ là bao nhiêu?")
        self.assertIsNotNone(plan)
        self.assertEqual((plan.operation, plan.entities), ("sum", ("lop lam", "lop do")))

    def test_shared_scope_anchors_keep_attribute_separate(self):
        self.assertEqual(shared_scope_terms("Thời hạn đăng ký của lớp Lam là gì?"),
                         ({"thoi", "han", "dang", "ky"}, {"lop", "lam"}))
        self.assertIsNone(shared_scope_terms("Thời hạn đăng ký lớp Lam là gì?"))

    def test_percentage_is_preserved_with_or_without_space(self):
        self.assertEqual(preserved_atoms("0,5 % và 2%"), {"0,5%", "2%"})

    def test_original_query_and_short_attribute(self):
        for question in ("Mức phí?", "Của lớp Lam, học phí là bao nhiêu?", "GPA tối thiểu?"):
            intent = interpret(self.repo, self.ollama, 1, question, 1)
            self.assertEqual(intent.question, question)
            self.assertFalse(intent.clarification)

    def test_ambiguous_reference(self):
        intent = interpret(self.repo, self.ollama, 1, "Thế còn cái đó?", 1)
        self.assertTrue(intent.clarification)
        self.ollama.interpret_question.assert_not_called()

    def test_model_errors_keep_original_explicit_query(self):
        question = "Học phí lớp Lam, đồng thời kiểm tra lịch học"
        for raw in (
            '{"question":"","requirements":[],"clarification":"Bạn hỏi trường nào?"}',
            '{"question":"Học phí lớp Lam, đồng thời kiểm tra lịch học","requirements":[],"clarification":""}',
            '{"question":"Học phí lớp Đỏ","requirements":["Học phí lớp Đỏ","lịch học"],"clarification":""}',
            '{"question":"Học phí lớp Lam","clarification":""}',
            '{"question":',
        ):
            with self.subTest(raw=raw):
                ollama = OllamaService()
                ollama._chat = Mock(return_value=raw)
                intent = interpret(self.repo, ollama, 1, question, 1)
                self.assertEqual(intent.question, question)
                self.assertFalse(intent.clarification)
                self.assertFalse(intent.requirements)
        for status in (503, 504):
            self.ollama.interpret_question.side_effect = OllamaError("Unavailable", status)
            self.assertEqual(interpret(self.repo, self.ollama, 1, question, 1).question, question)

    def test_revision_discards_inferred_entity_and_scale(self):
        row = {"intent": "Lớp Lam có ngưỡng 3/4 không?", "content": "Có đạt với 3 không?",
               "scale": "4", "memory_revision": 5}
        self.assertEqual(previous_intent(row, 5), row["intent"])
        self.assertEqual(previous_intent(row, 6), row["content"])

    def test_explicit_reference_switches(self):
        cases = (
            ("Còn lớp Tím thì sao?", "Học phí lớp Lam là bao nhiêu?", "Học phí lớp Tím là bao nhiêu?"),
            ("Thế năm 2026 thì sao?", "Học phí năm 2025 là bao nhiêu?", "Học phí năm 2026 là bao nhiêu?"),
            ("Còn lớp Tím thì sao?", "Học phí lớp Lam và lớp Đỏ chênh lệch bao nhiêu?", None),
            ("Còn năm khác thì sao?", "Học phí năm 2025 là bao nhiêu?", None),
        )
        for question, previous, expected in cases:
            with self.subTest(question=question):
                self.assertEqual(replace_reference(question, previous), expected)

    def test_rewrite_keeps_number_identifier_and_unit(self):
        self.repo.recent_context.return_value = [
            {"intent": "Máy RX-29 có đủ RAM?", "content": "Máy RX-29 có đủ RAM?", "scale": None,
             "clarification": None, "memory_revision": 1}
        ]
        ollama = OllamaService()
        question = "Còn RX-29 nếu có 8 GB thì sao?"
        for altered in ("RX-29 có đủ với 8 MB?", "RX-19 có đủ với 8 GB?", "RX-29 có đủ với 9 GB?"):
            ollama._chat = Mock(return_value=f'{{"question":"{altered}","clarification":"","requirements":[]}}')
            self.assertTrue(interpret(self.repo, ollama, 1, question, 1).clarification)


if __name__ == "__main__":
    unittest.main()
