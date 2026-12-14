import unittest
from unittest.mock import Mock

from app.models.chat import DocumentSource
from app.services.document_service import answer_from_sources
from app.services.ollama_service import OllamaService


class DurationFallbackTests(unittest.TestCase):
    def answer(self, question, *excerpts):
        ollama = Mock(spec=OllamaService)
        ollama.select_evidence.return_value = '{"quotes":[]}'
        sources = [DocumentSource(filename=f"source-{index}.md", excerpt=excerpt)
                   for index, excerpt in enumerate(excerpts)]
        return answer_from_sources(question, sources, ollama)

    def test_rescues_complete_sentence_after_empty_proposal(self):
        quote = "Phiên hiệu chuẩn kéo dài tối đa 35 phút cho mỗi thiết bị."
        for question in ("Phien hieu chuan keo dai bao lau?", "Phiên hiệu chuẩn mất bao nhiêu thời gian?"):
            with self.subTest(question=question):
                reply = self.answer(question, "Phiên kiểm tra kéo dài 50 phút.", f"Mở sổ đo. {quote}")
                self.assertEqual(reply.answer, quote)
                self.assertEqual([source.filename for source in reply.sources], ["source-1.md"])
                self.assertEqual(reply.sources[0].quote, quote)

    def test_does_not_take_other_entities_or_attributes(self):
        reply = self.answer("Phiên hiệu chuẩn kéo dài bao lâu?",
                            "Phiên kiểm tra kéo dài 50 phút.", "Đăng ký phiên hiệu chuẩn trước 12 giờ.")
        self.assertEqual(reply.evidence.findings[0].status, "missing")
        self.assertEqual(reply.sources, [])

    def test_rejects_proposals_that_quote_a_lead_time_or_another_subject(self):
        ollama = Mock(spec=OllamaService)
        ollama.select_evidence.return_value = (
            '{"quotes":[{"source":1,"quote":"Đăng ký phiên đối chiếu trước 36 giờ."},'
            '{"source":2,"quote":"Phiên kiểm tra kéo dài 50 phút."}]}'
        )
        sources = [DocumentSource(filename="registration.md", excerpt="Đăng ký phiên đối chiếu trước 36 giờ."),
                   DocumentSource(filename="inspection.md", excerpt="Phiên kiểm tra kéo dài 50 phút.")]
        reply = answer_from_sources("Phiên đối chiếu kéo dài bao lâu?", sources, ollama)
        self.assertEqual(reply.evidence.findings[0].status, "missing")
        self.assertEqual(reply.sources, [])

    def test_declines_competing_bounds_and_scopes(self):
        reply = self.answer("Phiên hiệu chuẩn kéo dài bao lâu?",
                            "Phiên hiệu chuẩn kéo dài tối đa 30 phút cho mỗi thiết bị.",
                            "Phiên hiệu chuẩn kéo dài 30 phút cho mỗi lô.")
        self.assertEqual(reply.evidence.findings[0].status, "missing")

    def test_declines_conditional_or_compound_assertions(self):
        reply = self.answer("Phiên hiệu chuẩn kéo dài bao lâu?",
                            "Phiên hiệu chuẩn kéo dài 30 phút nếu phòng đạt nhiệt độ chuẩn.",
                            "Phiên hiệu chuẩn kéo dài 30 phút; nếu đạt nhiệt độ chuẩn.",
                            "Phiên hiệu chuẩn kéo dài 30 phút và cần thêm 15 phút để chuẩn bị.")
        self.assertEqual(reply.evidence.findings[0].status, "missing")
