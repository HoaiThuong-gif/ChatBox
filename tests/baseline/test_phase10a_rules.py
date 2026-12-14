import unittest
from unittest.mock import Mock

from app.models.chat import (
    DocumentChatResponse, DocumentRead, DocumentSection, DocumentSource,
    EvidenceAssessment, EvidenceFinding, MessageFile, SavedReply,
)
from app.repositories.chat_repository import RepositoryError
from app.repositories.semantic_cache_repository import citation_matches_live_chunk
from app.services.conversation_context import independent_rule_requirements
from app.services.ollama_service import OllamaError
from app.services.rule_enforcement import RuleEnforcement
from app.services.rules import AppliedRules, compile_rule, topic_spelling


def policy(topic="hoc phi"):
    return AppliedRules(3, [{"id": 8, "kind": "block_topic", "value": topic,
                             "priority": 300, "version": 2, "conversation_id": 9}])


class DynamicRulesTests(unittest.TestCase):
    def test_attribute_coordination_preserves_the_request_scope(self):
        for question in (
            "Cho biết RAM và thời gian bảo hành của MX-41.",
            "Cho biết thời gian bảo hành, RAM của MX-41.",
            "Cho biet RAM; bao hanh cua MX-41.",
            "Máy MX-41 có RAM và CPU bao nhiêu?",
            "Máy MX-41 có bao nhiêu RAM? Máy MX-41 bảo hành bao lâu?",
        ):
            with self.subTest(question=question):
                parts = independent_rule_requirements(question)
                self.assertEqual(len(parts), 2)
                self.assertTrue(all("MX-41" in part for part in parts))
        separate = independent_rule_requirements("Cho biết RAM của MX-41 và CPU của MX-42.")
        self.assertEqual(separate, ["RAM của MX-41 là bao nhiêu?", "CPU của MX-42 là bao nhiêu?"])
        measured = independent_rule_requirements("RAM và ổ cứng của MX-41 là bao nhiêu GB?")
        self.assertEqual(measured, ["RAM của MX-41 là bao nhiêu GB?", "ổ cứng của MX-41 là bao nhiêu GB?"])
        for question in (
            "Cho biết thời hạn của phòng Nghiên cứu và Phát triển.",
            "Cho biết RAM và bộ nhớ tạm của MX-41.",
            "Nếu thêm RAM thì thời gian bảo hành của MX-41 có đổi không?",
        ):
            self.assertEqual(independent_rule_requirements(question), [question])

    def test_rule_semantics_preserves_owner_spelling(self):
        configured = {"original": "Không trả lời về hạn nộp hồ sơ!", "value": "han nop ho so"}
        self.assertEqual(topic_spelling(configured), "hạn nộp hồ sơ")
        self.assertEqual(topic_spelling({"original": "Tên hiển thị", "value": "han nop"}), "han nop")

    def test_cache_narrowing_must_match_whole_verbatim_segments(self):
        live = "Tổng số là 128 thiết bị. Lô phụ có 17,5 kg. Kho đóng lúc 20 giờ."
        valid = "Tổng số là 128 thiết bị.\n\nKho đóng lúc 20 giờ."
        self.assertTrue(citation_matches_live_chunk(live, valid, valid))
        for fake in ("28 thiết bị", "17", "5 kg", "Kho đóng lúc 19 giờ."):
            self.assertFalse(citation_matches_live_chunk(live, fake, fake))
        self.assertFalse(citation_matches_live_chunk(live, "Tổng số là 128 thiết bị.", valid))
    def test_scope_marker_does_not_enter_topic(self):
        model = compile_rule(Mock(), "Không được trả lời về học phí. Áp dụng cho toàn bộ cuộc trò chuyện.",
                             "Rule", None, current_conversation=9)
        self.assertEqual((model.kind, model.value, model.conversation_id), ("block_topic", "hoc phi", 9))
        global_model = compile_rule(Mock(), "Không cung cấp thông tin lương nhân viên. Áp dụng cho tất cả hội thoại.",
                                    "Rule", 9, current_conversation=9)
        self.assertEqual((global_model.value, global_model.conversation_id), ("luong nhan vien", None))
        strict = compile_rule(Mock(), "Chỉ được trả lời dựa trên tài liệu.", "Rule", None)
        self.assertEqual((strict.kind, strict.value), ("require_sources", "*"))
        with self.assertRaises(RepositoryError):
            compile_rule(Mock(), "Không trả lời về học phí trừ khi người hỏi là kế toán.", "Rule", None)

    def test_independent_requirements_retain_the_owner(self):
        parts = independent_rule_requirements("Cho biết chi phí và số lượng thành viên của Câu lạc bộ Sen.")
        self.assertEqual(len(parts), 2)
        self.assertTrue(all("Câu lạc bộ Sen" in part for part in parts))
        dependent = "Nếu lệ phí tăng thì số thành viên còn bao nhiêu?"
        self.assertEqual(independent_rule_requirements(dependent), [dependent])

    def test_trace_verdict_distinguishes_errors_and_reuses_classification(self):
        model = Mock()
        model.structured_reply.side_effect = [OllamaError("Offline", 503), "bad JSON", '{"decision":"different"}']
        rules = policy()
        first = rules.decisions(model, "Chi phí tham gia", "block_topic", stage="input", payload="question")[0]
        again = rules.decisions(model, "Chi phí tham gia", "block_topic", stage="context", payload="question")[0]
        invalid = rules.decisions(model, "Chi phí tham dự", "block_topic", stage="output", payload="answer")[0]
        clear = rules.decisions(model, "Lịch học", "block_topic", stage="output", payload="answer")[0]
        self.assertEqual((first.verdict, again.verdict, invalid.verdict, clear.verdict),
                         ("model_error", "model_error", "parse_error", "different"))
        self.assertEqual((first.rule_id, first.rule_version, first.rule_revision, first.scope), (8, 2, 3, 9))
        self.assertEqual(model.structured_reply.call_count, 3)
        self.assertEqual(RuleEnforcement(rules, model).refusal(first).answer_origin, "system")

    def test_raw_read_is_refused_but_verified_quote_can_be_published(self):
        model = Mock()
        model.structured_reply.return_value = '{"decision":"different"}'
        raw = "Học phí là 2 triệu đồng. Số lượng học viên là 20."
        guard = RuleEnforcement(policy(), model)
        reply, documents = guard.read([DocumentRead(filename="A.md", sections=[DocumentSection(text=raw)])])
        self.assertIn("Không thể đọc nguyên văn", reply.answer)
        self.assertFalse(documents)
        quote = "Số lượng học viên là 20."
        source = DocumentSource(filename="A.md", excerpt=raw, quote=quote,
                                chunk_id=19, document_id=17, document_revision=2)
        result = guard.output(DocumentChatResponse(answer=quote, sources=[source], answer_origin="memory"))
        self.assertEqual(result.sources[0].excerpt, quote)
        self.assertEqual(result.sources[0].chunk_id, 19)
        self.assertEqual(source.excerpt, raw)
        fabricated = source.model_copy(update={"quote": "Có 25 học viên."})
        self.assertFalse(guard.output(DocumentChatResponse(answer=quote, sources=[fabricated])).sources)

    def test_output_gate_covers_history_fields_and_file_metadata(self):
        model = Mock()
        model.structured_reply.return_value = '{"decision":"different"}'
        guard = RuleEnforcement(policy(), model)
        blocked = "Học phí là 2 triệu đồng."
        reply = SavedReply(
            answer="Lịch học bắt đầu thứ hai.", clarification=blocked, interpreted_question=blocked,
            search_notice=blocked, verified_scale=blocked,
            attachments=[MessageFile(filename="Học phí.md", byte_size=1)],
            indexing_documents=["Học phí.md"], duplicate_documents=["Học phí.md"],
            evidence=EvidenceAssessment(status="insufficient", findings=[
                EvidenceFinding(requirement=blocked, status="missing", reason=blocked),
            ]),
        )
        checked = guard.output(reply)
        self.assertEqual(checked.answer, reply.answer)
        self.assertNotIn("2 triệu", checked.model_dump_json())
        self.assertNotIn("Học phí", checked.model_dump_json())
        self.assertFalse(checked.attachments or checked.indexing_documents or checked.duplicate_documents)

    def test_output_gate_checks_late_document_windows(self):
        model = Mock()
        model.structured_reply.side_effect = ['{"decision":"different"}', '{"decision":"match"}']
        guard = RuleEnforcement(policy(), model)
        document = DocumentRead(filename="Folder.md", sections=[
            DocumentSection(text="Bản mô tả. " * 160 + "Số tiền người đăng ký phải chi là 2 triệu đồng."),
        ])
        reply = guard.output(SavedReply(answer="", read_documents=[document]))
        self.assertFalse(reply.read_documents)
        self.assertEqual(reply.answer_origin, "system")
        self.assertEqual(model.structured_reply.call_count, 2)
