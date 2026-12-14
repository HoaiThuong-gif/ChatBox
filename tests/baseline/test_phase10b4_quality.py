"""Regression controls for the targeted requirement and grounding fixes."""

import json
import unittest

from run_baseline import ROOT
from app.models.chat import DocumentSource
from app.services.conversation_context import evidence_questions, inherit_processing_scope
from app.services.document_comparison import (
    combine_evidence, comparison_for, fee_candidates, numeric_evidence, scoped_candidates,
)
from app.services.document_service import verify_processing_duration, verify_proposals
from app.services.rule_enforcement import RuleEnforcement


def source(text, index=1):
    return DocumentSource(filename=f"note-{index}.md", excerpt=text, chunk_id=index, processing_key=str(index))


class QuoteProposal:
    def select_evidence(self, question, excerpts, **kwargs):
        return json.dumps({"quotes": [{"source": 1, "quote": excerpts[0]}], "conflict": False})


class TargetedQualityTests(unittest.TestCase):
    def test_shared_fees_decompose_in_order(self):
        for question, expected in (
            ("Quỹ Bình Minh thu phí nội bộ và phí quốc tế bao nhiêu?", ["noi bo", "quoc te"]),
            ("Phi quoc te, noi bo, va duy tri cua quy bl bao nhieu?", ["quoc te", "noi bo", "duy tri"]),
            ("Phí quốc tế và nội bộ của Quỹ Bình Minh là bao nhiêu?", ["quoc te", "noi bo"]),
        ):
            with self.subTest(question=question):
                parts = evidence_questions(question)
                self.assertEqual([part.split(" của ", 1)[0] for part in parts], [f"phi {item}" for item in expected])
        parts = evidence_questions("Phí nội bộ của Quỹ Bình Minh là bao nhiêu? Phí quốc tế của Quỹ Lam là bao nhiêu?")
        self.assertEqual(len(parts), 2)
        self.assertIn("Quỹ Lam", parts[1])

    def test_filing_context_only_uses_explicit_place(self):
        first = "Đến đâu nộp hồ sơ tại Vân Cốc?"
        self.assertIn("Vân Cốc", inherit_processing_scope(first, "Hồ sơ đó xử lý mất bao nhiêu ngày làm việc?"))
        explicit = "Xử lý hồ sơ của Bến Dừa mất bao nhiêu ngày làm việc?"
        self.assertEqual(inherit_processing_scope(first, explicit), explicit)
        bare = "Xử lý mất bao nhiêu ngày làm việc?"
        self.assertEqual(inherit_processing_scope("Đến đâu nộp hồ sơ?", bare), bare)

    def test_scoped_duration_and_ambiguity(self):
        question = "Thời gian xử lý hồ sơ tại Vân Cốc là bao nhiêu ngày làm việc?"
        good = source("Hồ sơ đăng ký tại xã Vân Cốc được xử lý trong 8 ngày làm việc.")
        outside = source("Hồ sơ đăng ký tại xã Bến Dừa được xử lý trong 5 ngày làm việc.", 2)
        calendar = source("Hồ sơ đăng ký tại xã Vân Cốc được xử lý trong 2 ngày.", 3)
        alternative = source("Hồ sơ gia hạn tại xã Vân Cốc được xử lý trong 6 ngày làm việc.", 4)
        answer = verify_processing_duration(question, "van coc", [good, outside, calendar])
        self.assertEqual([item.chunk_id for item in answer.sources], [1])
        answer = verify_processing_duration(question, "van coc", [good, alternative])
        self.assertTrue(answer.clarification)
        self.assertFalse(answer.sources)

    def test_operands_match_owner_and_subtype_and_convert_currency(self):
        question = "Phí quốc tế và nội bộ của Quỹ Nắng chênh lệch bao nhiêu?"
        plan = comparison_for(question)
        candidates = [
            source("Phí chuyển khoản quốc tế của Quỹ Nắng là 32 nghìn đồng."),
            source("Phí nội bộ của Quỹ Nắng là 3000 đồng.", 2),
            source("Phí nội bộ của Quỹ Sương là 7000 đồng.", 3),
            source("Phí nội bộ của Quỹ Nắng là 3 nghìn đồng.", 4),
        ]
        operands = [numeric_evidence(scoped_candidates(plan, side, candidates), currency=True) for side in (0, 1)]
        result = combine_evidence(plan, operands)
        self.assertIn("29000 đồng", result.answer)
        self.assertEqual({item.chunk_id for item in result.sources}, {1, 2})
        for original in (
            [candidates[0]],
            [candidates[0], source("Phí nội bộ của Quỹ Nắng là 8 ngày.", 5)],
            [*candidates, source("Phí nội bộ của Quỹ Nắng là 9 nghìn đồng.", 5)],
        ):
            operands = [numeric_evidence(scoped_candidates(plan, side, original), currency=True) for side in (0, 1)]
            self.assertNotIn("Chênh lệch:", combine_evidence(plan, operands).answer)
        self.assertEqual(fee_candidates("quy nang", "phi duy tri", candidates), [])

    def test_explicit_attribute_rejects_related_quote_with_positive_controls(self):
        for question, wrong, right in (
            ("Mã hộ chiếu của cán bộ quầy 12 là gì?", "Cán bộ tiếp nhận tại quầy 12.",
             "Mã hộ chiếu của cán bộ quầy 12 là CV-818."),
            ("Số điện thoại của trạm trực là gì?", "Mã đặt lịch của trạm trực là NV-173.",
             "Số liên lạc của trạm trực là 0211002000."),
            ("Học phí lớp Ngọc là bao nhiêu?", "Chỉ tiêu lớp Ngọc là 18 học viên.",
             "Tiền học lớp Ngọc là 18 nghìn đồng."),
            ("Tiền phạt ở Kho Mây là bao nhiêu?", "Thời hạn mượn ở Kho Mây là 7 ngày.",
             "Mức phạt ở Kho Mây là 7 nghìn đồng."),
            ("Ngày hết hạn của thẻ Nắng là gì?", "Ngày bắt đầu của thẻ Nắng là 18 tháng 7.",
             "Thẻ Nắng hết hạn vào 18 tháng 7."),
        ):
            with self.subTest(question=question):
                self.assertIsNone(verify_proposals(question, [source(wrong)], QuoteProposal(),
                                                   with_context=False, partial=False))
                self.assertIsNotNone(verify_proposals(question, [source(right)], QuoteProposal(),
                                                      with_context=False, partial=False))

    def test_dynamic_rule_checks_operands_before_calculation(self):
        guard = object.__new__(RuleEnforcement)
        guard.block_rules = True
        visits = []
        def denied(text, stage, payload, requirement):
            visits.append((text, stage, payload, requirement))
            return "blocked" if "phi noi bo" in text else None
        guard.denied = denied
        self.assertEqual(guard.denied_calculation_operand(
            "Phí quốc tế và nội bộ của Quỹ Nắng chênh lệch bao nhiêu?", 1), "blocked")
        self.assertEqual([item[2] for item in visits], ["calculation_operand"] * 2)


if __name__ == "__main__":
    unittest.main()
