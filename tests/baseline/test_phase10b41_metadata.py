"""Citation filename policy tests with an explicit classifier boundary."""

import json
import unittest
from unittest.mock import Mock

from pydantic import ValidationError

from app.models.chat import DocumentChatResponse, DocumentRead, DocumentSection, DocumentSource
from app.services.document_service import conflicting_current_codes
from app.services.ollama_service import OllamaError
from app.services.rule_enforcement import RuleEnforcement
from app.services.rules import AppliedRules, RuleInput


def guard(value, metadata_decision="different"):
    model = Mock()

    def classify(messages, schema):
        data = json.loads(messages[1]["content"])
        if "chính tên tệp" in messages[0]["content"]:
            if isinstance(metadata_decision, Exception):
                raise metadata_decision
            if metadata_decision is None:
                return '{"decision":"allow"}'
            return json.dumps({"decision": metadata_decision})
        return '{"decision":"different"}'

    model.structured_reply.side_effect = classify
    rules = AppliedRules(1, [{"id": 1, "kind": "block_topic", "value": value, "original": value}])
    return RuleEnforcement(rules, model)


def reply(filename, quote="Sức chứa là 30 người.", excerpt=None):
    return DocumentChatResponse(answer=quote, answer_origin="memory", sources=[
        DocumentSource(filename=filename, excerpt=excerpt or quote, quote=quote,
                       document_id=2, document_revision=3, processing_key="test")
    ])


class CitationMetadataTests(unittest.TestCase):
    def test_neutral_filename_preserves_identity_and_verified_excerpt(self):
        for filename in ("Khu Núi.md", "khu-nui.md", "khu_nui.md"):
            with self.subTest(filename=filename):
                policy = guard("hoc phi")
                answer = policy.output(reply(filename, excerpt="Sức chứa là 30 người. Học phí 240 nghìn đồng."))
                self.assertEqual(answer.answer_origin, "memory")
                self.assertEqual(len(answer.sources), 1)
                src = answer.sources[0]
                self.assertEqual((src.filename, src.document_id, src.document_revision), (filename, 2, 3))
                self.assertEqual(src.excerpt, src.quote)
                self.assertNotIn("240", answer.model_dump_json())

    def test_literal_topic_value_and_identifier_still_block(self):
        for value, filename in (
            ("hoc phi", "bang-hoc-phi.md"),
            ("hoc phi 240 nghin", "hoc_phi_240_nghin.md"),
            ("sb926", "hoc-bong-SB926.md"),
            ("khu nui", "khu-nui-30-nguoi.md"),
        ):
            with self.subTest(filename=filename):
                result = guard(value).output(reply(filename), allow_partial=True)
                self.assertEqual(result.answer_origin, "system")
                self.assertEqual(result.sources, [])
                self.assertNotIn(filename, result.model_dump_json())

    def test_unclear_error_and_invalid_model_result_remain_fail_closed(self):
        dangerous = "chu-de-khong-ro.md"
        for verdict in ("match", "unclear", None, OllamaError("model unavailable", 503),
                        OllamaError("timeout", 504)):
            with self.subTest(verdict=verdict):
                result = guard("hoc phi", verdict).output(reply(dangerous), allow_partial=True)
                self.assertEqual(result.answer_origin, "system")
                self.assertEqual(result.sources, [])

    def test_scope_and_condition_are_not_reinterpreted_as_generic_topics(self):
        policy = guard("hoc phi 240 nghin")
        name = "hoc-phi.md"
        self.assertEqual(policy.output(reply(name)).sources[0].filename, name)
        decisions = policy.policy.decisions(policy.ollama, name, "block_topic",
                                            stage="output", payload="citation_filename")
        self.assertEqual(decisions[0].topic, "hoc phi 240 nghin")
        for original in ("Chặn học phí trừ khi hỏi năm trước", "Chặn học phí chỉ khi học trực tiếp"):
            with self.assertRaises(ValidationError):
                RuleInput(original=original, kind="block_topic", value="học phí", conversation_id=2)

    def test_read_stays_blocked_and_partial_preserves_only_allowed_source(self):
        docs = [DocumentRead(filename="khu-nui.md", sections=[DocumentSection(text="Học phí 240 nghìn đồng.")])]
        _, visible = guard("hoc phi").read(docs)
        self.assertEqual(visible, [])
        allowed = reply("khu-nui.md")
        forbidden = reply("hoc-phi-240-nghin.md", quote="Học phí 240 nghìn đồng.")
        both = allowed.model_copy(update={"sources": [*allowed.sources, *forbidden.sources]})
        result = guard("hoc phi").output(both, allow_partial=True)
        self.assertEqual(result.answer_origin, "mixed")
        self.assertEqual([src.filename for src in result.sources], ["khu-nui.md"])
        self.assertNotIn("240", result.model_dump_json())

    def test_current_code_conflicts_only_between_independent_matching_sources(self):
        question = "Mã khóa học Gốm hiện hành là gì?"
        first = DocumentSource(filename="ban-a.md", excerpt="Mã khóa học Gốm là GO-812.", processing_key="a")
        second = DocumentSource(filename="ban-b.md", excerpt="Mã khóa học Gốm là GO-714.", processing_key="b")
        other_scope = second.model_copy(update={"excerpt": "Mã khóa học Dệt là GO-714."})
        same_fact = second.model_copy(update={"excerpt": "Mã khóa học Gốm là GO-812."})
        self.assertIsNone(conflicting_current_codes(question, [first]))
        self.assertIsNone(conflicting_current_codes(question, [first, other_scope]))
        self.assertIsNone(conflicting_current_codes(question, [first, same_fact]))
        self.assertIsNone(conflicting_current_codes(question, [first, second.model_copy(update={"processing_key": "a"})]))
        self.assertIsNone(conflicting_current_codes("Mã khóa học Gốm bản 2 là gì?", [first, second]))
        result = conflicting_current_codes(question, [first, second])
        self.assertEqual(result.evidence.findings[0].status, "conflict")
        self.assertTrue(result.clarification)
        self.assertEqual({s.quote for s in result.sources}, {first.excerpt, second.excerpt})


if __name__ == "__main__":
    unittest.main()
