import unittest

from app.models.chat import DocumentSource
from app.services.conversation_context import evidence_questions
from app.services.evidence_facts import verified_object_answer


class ScopedFactTests(unittest.TestCase):
    def test_equivalent_units_and_alias_preserve_two_citations(self):
        sources = [
            DocumentSource(filename="B.md", excerpt="Thiết bị OR-41 có RAM 2000 MB."),
            DocumentSource(filename="A.md", excerpt="Thiết bị OR_41 có RAM 2 GB."),
        ]
        reply = verified_object_answer("Thiết bị OR-41 có bao nhiêu RAM?", sources, [])
        self.assertEqual(reply.answer, sources[1].excerpt)
        self.assertEqual({source.filename for source in reply.sources}, {"A.md", "B.md"})

    def test_explicit_year_selects_matching_fact(self):
        sources = [
            DocumentSource(filename="A.md", excerpt="Năm 2024, thiết bị RD-51 có RAM 4 GB."),
            DocumentSource(filename="B.md", excerpt="Năm 2025, thiết bị RD-51 có RAM 8 GB."),
        ]
        reply = verified_object_answer("Năm 2024, thiết bị RD-51 có bao nhiêu RAM?", sources, [])
        self.assertIn(sources[0].excerpt, reply.answer)
        self.assertNotIn(sources[1].excerpt, reply.answer)
        self.assertEqual([source.filename for source in reply.sources], ["A.md"])
        self.assertEqual(reply.evidence.findings[0].status, "supported")

    def test_revision_is_not_an_independent_source(self):
        sources = [
            DocumentSource(document_id=7, document_revision=1, processing_key="old", filename="A.md",
                           excerpt="Thiết bị RD-51 có RAM 4 GB."),
            DocumentSource(document_id=7, document_revision=2, processing_key="new", filename="A.md",
                           excerpt="Thiết bị RD-51 có RAM 8 GB."),
        ]
        reply = verified_object_answer("Thiết bị RD-51 có bao nhiêu RAM?", sources, [])
        self.assertEqual(reply.evidence.findings[0].status, "partial")

    def test_conflict_in_bounded_pool_excludes_nearby_entity_and_unrelated_unit(self):
        source = DocumentSource(filename="A.md", excerpt="Thiết bị RD-51 có CPU 4 lõi.")
        extra = [
            DocumentSource(filename="B.md", excerpt="Thiết bị RD-51 có CPU 8 lõi."),
            DocumentSource(filename="C.md", excerpt="Thiết bị RD-52 có CPU 16 lõi."),
            DocumentSource(filename="D.md", excerpt="Thiết bị RD-51 có CPU 3 GHz."),
        ]
        reply = verified_object_answer("Thiết bị RD-51 có bao nhiêu lõi CPU?", [source], extra)
        self.assertEqual(reply.evidence.findings[0].status, "conflict")
        self.assertEqual({row.filename for row in reply.sources}, {"A.md", "B.md"})

    def test_code_prefix_is_not_a_conjunction(self):
        tail = "dung lượng ổ cứng của OR-41 là bao nhiêu?"
        self.assertEqual(evidence_questions("Thiết bị OR-41 có bao nhiêu RAM và dung lượng ổ cứng?"),
                         ["Thiết bị OR-41 có bao nhiêu RAM?", tail])
