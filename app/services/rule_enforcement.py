"""Guard public chat payloads while preserving internal evidence and owner data."""

import re

from app.models.chat import DocumentChatResponse, EvidenceAssessment, SavedReply
from app.services.conversation_context import independent_rule_requirements
from app.services.developer_debug import evidence, link_requirement_sources
from app.services.document_comparison import comparison_for
from app.services.document_service import is_summary_request, normalize_excerpt
from app.services.rules import AppliedRules, normalize


BLOCKED = "Nội dung thuộc chủ đề bị giới hạn bởi quy tắc đang áp dụng."
UNVERIFIED = "Chưa xác minh được nội dung theo quy tắc đang áp dụng."
READ_BLOCKED = "Không thể đọc nguyên văn tài liệu theo quy tắc đang áp dụng. Bạn có thể yêu cầu tổng hợp phần được phép."
PARTIAL_NOTICE = "Một phần yêu cầu bị giữ lại theo quy tắc đang áp dụng."


def allows_rule_filtering(question: str) -> bool:
    return is_summary_request(question) or bool(re.search(r"\btong hop\b", normalize(question)))


class RuleEnforcement:
    def __init__(self, policy: AppliedRules, ollama):
        self.policy = policy
        self.ollama = ollama
        self.block_rules = any(rule["kind"] == "block_topic" for rule in policy.rules)
        self.withheld = False

    def denied(self, text: str, stage: str, payload: str, requirement: int | None = None):
        verdicts = self.policy.decisions(self.ollama, text, "block_topic", stage=stage,
                                         payload=payload, requirement=requirement)
        rejected = next((verdict for verdict in verdicts if verdict.verdict == "match"), None)
        rejected = rejected or next((verdict for verdict in verdicts if verdict.verdict != "different"), None)
        if stage == "requirement":
            evidence("rule_requirement", question=text, requirement_index=requirement, payload_type=payload,
                     status="allowed" if rejected is None else "blocked" if rejected.verdict == "match" else "unverified")
        return rejected

    def allowed_parts(self, question: str) -> list[str]:
        proposed = independent_rule_requirements(question)
        if len(proposed) <= 1:
            return []
        allowed = [part for index, part in enumerate(proposed, 1)
                   if not self.denied(part, "requirement", "input_part", index)]
        return allowed if len(allowed) < len(proposed) else []

    def denied_calculation_operand(self, question: str, requirement: int | None = None):
        if not self.block_rules:
            return None
        plan = comparison_for(question)
        if plan and any(plan.attributes):
            for index in range(len(plan.entities)):
                if verdict := self.denied(plan.requirement(index), "requirement", "calculation_operand", requirement):
                    return verdict
        return None

    def refusal(self, verdict=None, message: str | None = None) -> DocumentChatResponse:
        self.withheld = True
        reason = "blocked" if verdict is not None and verdict.verdict == "match" else "unverified"
        evidence("rule_outcome", status=reason, policy_revision=self.policy.revision,
                 reason=verdict.reason if verdict else None,
                 phase=verdict.phase if verdict else None, rule_id=verdict.rule_id if verdict else None)
        return DocumentChatResponse(answer=message or (BLOCKED if reason == "blocked" else UNVERIFIED),
                                    answer_origin="system")

    def output(self, reply: DocumentChatResponse, *, allow_partial: bool = False,
               requirement: int | None = None) -> DocumentChatResponse:
        if (reply.answer_origin in {"qwen", "mixed"} and not reply.sources and
                self.policy.topics(self.ollama, reply.answer, "require_sources", stage="output", payload="answer")):
            evidence("rule_outcome", status="sources_required", policy_revision=self.policy.revision)
            self.withheld = True
            return DocumentChatResponse(answer="Quy tắc đang áp dụng yêu cầu nguồn tài liệu đã xác minh.",
                                        answer_origin="system")
        if not self.block_rules:
            evidence("rule_output", status="not_applicable", policy_revision=self.policy.revision)
            return reply
        denied = self.denied(reply.answer, "output", "answer", requirement)
        citation_denial = None
        kept = []
        whole_sources = {}
        removed = False
        for index, source in enumerate(reply.sources):
            retained = False
            reason = "quote_missing"
            quotes = source.quote.split("\n\n") if source.quote else []
            filename_denial = self.denied(source.filename, "output", "citation_filename", requirement)
            if not quotes or filename_denial:
                citation_denial = citation_denial or filename_denial
                if filename_denial:
                    reason = filename_denial.reason
                removed = True
            else:
                safe = []
                for quote in quotes:
                    normalized = normalize_excerpt(quote)
                    if not normalized or normalized not in normalize_excerpt(source.excerpt):
                        removed = True
                        reason = "quote_outside_excerpt"
                        continue
                    if verdict := self.denied(quote, "output", "quote", requirement):
                        citation_denial = citation_denial or verdict
                        reason = verdict.reason
                        removed = True
                        if allow_partial:
                            safe.extend(sentence for sentence in re.split(r"(?<=[.!?])\s+", quote)
                                        if not re.match(r"^(?:\d|(?:no|khoan do|muc nay|so tien do|it|that)\b)", normalize(sentence))
                                        if not self.denied(sentence, "output", "quote_sentence", requirement))
                    else:
                        safe.append(quote)
                if safe and (safe == quotes or allow_partial):
                    quotation = "\n\n".join(safe)
                    kept.append(source if source.excerpt == quotation else
                                source.model_copy(update={"quote": quotation, "excerpt": quotation}))
                    if safe == quotes:
                        whole_sources[index] = kept[-1]
                    retained = True
                    reason = "unchanged_excerpt" if source.excerpt == quotation else "excerpt_limited_to_quote"
            evidence("rule_citation", chunk_id=source.chunk_id, filename=source.filename, reason=reason,
                     status=("retained" if source.excerpt == quotation else "narrowed") if retained else "filtered",
                     requirement_index=requirement, policy_revision=self.policy.revision)
        if denied or removed:
            if not allow_partial or not kept:
                return self.refusal(denied or citation_denial)
            self.withheld = True
            if reply.verified_fact_groups:
                # Keep an entire verified group or omit it. Dropping one witness
                # must not turn a conflict into a seemingly definitive answer.
                groups = []
                kept = []
                for group in reply.verified_fact_groups:
                    indexes = range(group.first_source, group.end_source)
                    retained = all(index in whole_sources for index in indexes)
                    evidence("rule_fact_group", status="retained" if retained else "filtered",
                             finding=group.finding.status, policy_revision=self.policy.revision)
                    if retained:
                        groups.append(group)
                        kept.extend(whole_sources[index] for index in indexes)
                if not groups:
                    return self.refusal(denied or citation_denial)
                lines = [group.answer for group in groups]
                assessment = EvidenceAssessment.from_findings([group.finding for group in groups])
            else:
                if reply.evidence and any(finding.status == "conflict" for finding in reply.evidence.findings):
                    return self.refusal(denied or citation_denial)
                lines = list(dict.fromkeys(quote for source in kept for quote in source.quote.split("\n\n")))
                assessment = None
            reply = reply.model_copy(update={"answer": "\n\n".join(lines), "blocks": [], "evidence": assessment,
                                             "answer_origin": "mixed", "verified_fact_groups": []})
            if verdict := self.denied(reply.answer, "output", "filtered_answer", requirement):
                return self.refusal(verdict)

        if kept and requirement is not None:
            link_requirement_sources(kept)
        changes = {"sources": kept}
        for field in ("clarification", "interpreted_question", "search_notice", "verified_scale"):
            value = getattr(reply, field)
            if value and self.denied(value, "output", field, requirement):
                changes[field] = None
        if reply.evidence:
            findings = []
            for finding in reply.evidence.findings:
                clean = {}
                if self.denied(finding.requirement, "output", "evidence_requirement", requirement):
                    clean["requirement"] = "Yêu cầu đang xử lý"
                # Findings can contain arbitrary text or content-derived reasons. Publish only the verified status.
                clean["reason"] = "Kết quả đối chiếu nguồn đã được kiểm tra theo quy tắc hiện tại."
                findings.append(finding.model_copy(update=clean))
            changes["evidence"] = reply.evidence.model_copy(update={"findings": findings})
        if isinstance(reply, SavedReply):
            for name in ("indexing_documents", "duplicate_documents"):
                changes[name] = self.filenames(getattr(reply, name), name)
            changes["attachments"] = [item for item in reply.attachments
                                      if not self.denied(item.filename, "output", "attachment_filename")]
            if reply.read_documents:
                read_reply, documents = self.read(reply.read_documents)
                if not documents:
                    changes.update(read_reply.model_dump(exclude_defaults=True), read_documents=[])
                changes["read_documents"] = documents
        evidence("rule_output", status="filtered" if self.withheld else "allowed",
                 origin=reply.answer_origin, policy_revision=self.policy.revision)
        return reply.model_copy(update=changes)

    def read(self, documents):
        for document in documents:
            text = "\n".join([document.filename, document.review_reason or "",
                              *(section.text for section in document.sections)])
            if verdict := self.denied(text, "output", "read_documents"):
                evidence("rule_read_documents", status="refused", policy_revision=self.policy.revision)
                return self.refusal(verdict, READ_BLOCKED), []
        if self.block_rules:
            evidence("rule_read_documents", status="allowed", policy_revision=self.policy.revision)
        return DocumentChatResponse(answer=""), documents

    def attachments(self, attachments):
        if not self.block_rules:
            return attachments
        return [item for item in attachments if not self.denied(item["filename"], "output", "attachment_filename")]

    def filenames(self, names: list[str], payload: str) -> list[str]:
        if not self.block_rules:
            return names
        return [name for name in names if not self.denied(name, "output", payload)]
