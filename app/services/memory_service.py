import json
import unicodedata
import logging
import re
import sqlite3
from time import perf_counter
from collections.abc import Iterable
from contextlib import nullcontext
from hashlib import sha256
from pydantic import ValidationError

from app.models.chat import DocumentChatResponse, DocumentRead, DocumentSection, DocumentSource, EvidenceAssessment, SavedReply
from app.repositories.chat_repository import ChatRepository, RepositoryError
from app.repositories.memory_repository import MemoryRepository, memory_lock
from app.repositories.rule_repository import RuleRepository
from app.repositories.semantic_cache_repository import sources_live
from app.services.document_comparison import (
    comparison_for, combine_evidence, fee_candidates, fee_scope, numeric_evidence,
    scoped_candidates,
)
from app.services.conversation_context import evidence_questions, independent_rule_requirements, interpret, shared_scope_terms
from app.services.document_outline import answer_outline
from app.services.document_analysis import full_answer, full_request
from app.services.knowledge_taxonomy import TAXONOMY_VERSION, classify_query
from app.services.document_service import (
    NO_EVIDENCE,
    EVIDENCE_BATCH_SIZE, MAX_CANDIDATES, MAX_UPLOAD_BYTES, DocumentChunk, answer_from_sources, assess_evidence,
    find_relevant_chunks, is_summary_request, normalized_words, search_terms, split_text,
)
from app.services.ollama_service import OllamaService
from app.services.semantic_search import SemanticSearch, trace_candidates
from app.services.source_relevance import relevance_for
from app.services.rules import STYLES, AppliedRules, chat_command, one_turn
from app.services.rule_enforcement import PARTIAL_NOTICE, RuleEnforcement, allows_rule_filtering
from app.services.semantic_cache import POLICY, SemanticCache, cacheable, partition
from app.services import table_session
from app.services.query_plan import detect
from app.services.table_answers import table_answer, table_request, markdown
from app.services.turn_intent import Request, classify, missing, previous_evidence, render
from app.services.answer_depth import LIMITS, resolve_depth, select_depth
from app.services.grounded_generation import generate
from app.services.developer_debug import enabled as debug_enabled, event, evidence, evidence_source, link_requirement_sources
from app.services.evidence_facts import identifier_keys
from app.services.scoped_scores import answer_scoped_scores, score_scopes
from app.services.storage_service import (
    answer_cache_key, blocking_extraction_warning, document_memory_item, extraction_warning, prepare_document, store_document,
)

MAX_FILES = 50
logger = logging.getLogger(__name__)
FILE_COMMAND = re.compile(
    r"^(?:(?:hãy|hay)\s+)?(?:học|hoc|ghi nhớ|ghi nho|nhớ|nho)\s+"
    r"(?:(?:nội dung|noi dung)\s+)?(?:cái này|cai nay|(?:tài liệu|tai lieu|tệp|tep|file)"
    r"(?:\s+(?:này|nay|đính kèm|dinh kem))?)[.!\s]*$",
    re.IGNORECASE,
)
NOTE_COMMAND = re.compile(
    r"^(?:(?:hãy|hay)\s+)?(?:ghi nhớ rằng|ghi nho rang|nhớ rằng|nho rang|học thông tin sau|hoc thong tin sau)"
    r"(?=[:：\s]|$)[\s:：,-]*(.*)$", re.IGNORECASE | re.DOTALL,
)
READ_COMMAND = re.compile(
    r"(?:(?:hay|vui long|ban co the) )?"
    r"(?:doc(?: nguyen van)?(?: giup (?:toi|minh|em))?|(?:hien thi|cho (?:toi|minh|em) xem)"
    r"(?: (?:toan bo )?noi dung)?) "
    r"(?:(?:nguyen van|toan bo) )?(?:noi dung )?(?:cua )?"
    r"(?:cai nay|(?:tai lieu|tep|file)(?: nay| dinh kem| nay dinh kem)?)"
    r"(?: giup (?:toi|minh|em))?(?: duoc khong| nhe)?"
)
YEAR_RANGE = re.compile(r"\b(20\d{2})[\s_.–—/-]{1,8}(20\d{2})\b")
ASKED_SCHOOL_YEAR = re.compile(r"\b(?:năm học|nam hoc)\s+(20\d{2})[\s_.–—/-]{1,8}(20\d{2})\b", re.I)


def read_attachment(repo: ChatRepository, document_id: int, filename: str | None = None,
                    *, full_text: bool = False) -> dict:
    with repo.connect() as db:
        document = dict(repo.require_document(db, document_id))
        processed = db.execute("SELECT * FROM document_texts WHERE processing_key = ?",
                               (document["processing_key"],)).fetchone()
    document["document_id"] = document["id"]
    document["filename"] = filename or document["filename"]
    document["review_reason"] = (MemoryRepository(repo).document_review(document["processing_key"])
                                 or blocking_extraction_warning(processed))
    document["extraction_warning"] = extraction_warning(processed)
    document["heading"] = processed["extracted_text"][:1000]
    if full_text:
        document["sections"] = (
            [DocumentSection(text=text, page=page) for page, text in enumerate(json.loads(processed["pages_json"]), 1)]
            if processed["pages_json"] is not None else [DocumentSection(text=processed["extracted_text"])]
        )
    else:
        document["chunks"] = [DocumentChunk(**item) for item in json.loads(processed["chunks_json"])]
    return document


def reprocess_memory(repo: ChatRepository, memory_id: int) -> dict:
    memory = MemoryRepository(repo)
    original = memory.reprocess_source(memory_id)
    processed, item = None, None
    try:
        if not original["storage_name"]:
            raise ValueError("Không tìm thấy tệp gốc để xử lý lại.")
        path = repo.upload_path(original["storage_name"])
        with path.open("rb") as source:
            content = source.read(MAX_UPLOAD_BYTES + 1)
        if len(content) > MAX_UPLOAD_BYTES:
            raise ValueError("Tệp gốc vượt quá giới hạn 5 MB.")
        if sha256(content).hexdigest() != original["content_sha256"]:
            raise ValueError("Tệp gốc đã thay đổi trên đĩa. Hãy đính kèm bản mới.")
        # Dùng đuôi của tệp lưu trên máy chủ để đọc, kể cả khi tên trong Memory đã đổi.
        processed = prepare_document(path.name, content)
        warning = blocking_extraction_warning(processed)
        if not warning:
            chunks = [DocumentChunk(**chunk) for chunk in json.loads(processed["chunks_json"])]
            item = document_memory_item(original["source"], processed["processing_key"], chunks)
    except OSError:
        warning = "Không đọc được tệp gốc trên máy chủ."
    except ValueError as error:
        warning = str(error)
    try:
        memory.finish_reprocessing(memory_id, original, processed, item, warning)
    except sqlite3.DatabaseError as error:
        logger.exception("Could not commit reprocessing for Memory item %s", memory_id)
        raise RepositoryError("Không lưu được kết quả xử lý lại. Bản đang lưu vẫn còn.", 500) from error
    return memory.get_item(memory_id)


def sync_legacy_documents(repo: ChatRepository) -> None:
    memory = MemoryRepository(repo)
    for document_id in memory.pending_imports():
        attachment = read_attachment(repo, document_id)
        if attachment["chunks"] or attachment["review_reason"]:
            item = document_memory_item(attachment["filename"], attachment["processing_key"], attachment["chunks"],
                                        attachment["review_reason"])
            memory.finish_import(document_id, item)


def memory_entry(source: str, kind: str, signature: str, chunks: list[DocumentChunk]) -> dict:
    return {
        "source": source,
        "kind": kind,
        "fingerprint": sha256(f"{kind}:{signature}".encode("utf-8")).hexdigest(),
        "chunks": [(chunk, " ".join(normalized_words(f"{source} {chunk.context} {chunk.text}"))) for chunk in chunks],
    }


def match_sources(question: str, attachments: list[dict], saved: list[dict],
                  *, hybrid: bool = False, limit: int = MAX_CANDIDATES) -> list[DocumentSource]:
    source_by_chunk = {}
    semantic_order = []
    for item in attachments:
        for chunk in item["chunks"]:
            candidate = DocumentChunk(chunk.text, chunk.page, f"{item['filename']} {chunk.context}", chunk.page_end)
            source_by_chunk.setdefault(candidate, DocumentSource(
                filename=item["filename"], excerpt=chunk.text, page=chunk.page, page_end=chunk.page_end,
                context=candidate.context, document_id=item["document_id"], document_revision=item["revision"],
                processing_key=item["processing_key"],
            ))
    # Keep only explicitly attached chunks for the fallback after hybrid ranking.
    attachment_chunks = list(source_by_chunk) if hybrid else []
    for item in saved:
        chunk = DocumentChunk(item["text"], item["page"], f"{item['source']} {item['context']}", item["page_end"])
        source = DocumentSource(
            filename=item["source"], excerpt=item["text"], page=item["page"], page_end=chunk.page_end,
            memory_id=item["memory_id"],
            chunk_id=item["chunk_id"],
            processing_key=item["processing_key"],
            context=chunk.context, semantic_score=item.get("similarity", 0),
        )
        existing = source_by_chunk.setdefault(chunk, source)
        if debug_enabled() and existing is not source and existing.chunk_id != source.chunk_id:
            evidence("shortlist_decision", candidates=[
                {"chunk_id": source.chunk_id, "reason": "deduplication",
                 "retained_chunk_id": existing.chunk_id, "retained_document_id": existing.document_id}
            ])
        existing.semantic_score = max(existing.semantic_score, source.semantic_score)
        semantic_order.append(existing)
    if hybrid and semantic_order:
        by_excerpt = {}
        for source in semantic_order:
            retained = by_excerpt.setdefault((source.filename, source.excerpt, source.page, source.page_end), source)
            if retained is not source and debug_enabled():
                evidence("shortlist_decision", candidates=[
                    {"chunk_id": source.chunk_id, "reason": "deduplication", "retained_chunk_id": retained.chunk_id}
                ])
        candidates = list(by_excerpt.values())
        shortlist = candidates[:limit]
        attachment_ids = {item["document_id"] for item in attachments}
        # Salvage an explicitly attached source only if fusion left it outside the shortlist.
        existing = candidates if any(source.document_id in attachment_ids for source in shortlist) else shortlist
        direct = [source_by_chunk[chunk] for chunk in find_relevant_chunks(question, attachment_chunks, limit=limit)
                  if source_by_chunk[chunk] not in existing]
        selected = [*shortlist, *direct][:max(limit,EVIDENCE_BATCH_SIZE)]
        if debug_enabled():
            evidence("shortlist_decision", candidates=[
                {"chunk_id": source.chunk_id, "reason": "shortlist_limit"}
                for source in candidates[limit:] if source not in selected
            ])
        return selected
    else:
        relevant = find_relevant_chunks(question, list(source_by_chunk), limit=None)
        ranked = [source_by_chunk[chunk] for chunk in relevant]
        if debug_enabled():
            eligible = set(relevant)
            evidence("shortlist_decision", candidates=[
                dict(evidence_source(source), reason="keyword_shortlist_overlap")
                for chunk, source in source_by_chunk.items() if chunk not in eligible
            ])
    # Dành chỗ cho đoạn tốt nhất của từng nguồn trước khi bổ sung đoạn cùng tài liệu.
    primary = {}
    extra = []
    for source in ranked:
        key = source.memory_id if source.memory_id is not None else source.filename
        if key in primary:
            extra.append(source)
        else:
            primary[key] = source
    if not hybrid and len(primary) > EVIDENCE_BATCH_SIZE:
        if debug_enabled():
            evidence("shortlist_decision", candidates=[
                dict(evidence_source(source), reason="keyword_source_group_limit") for source in extra
            ])
        return list(primary.values())
    limit = max(limit,EVIDENCE_BATCH_SIZE) if len(primary) > 1 else limit
    ordered = [*primary.values(), *extra]
    if debug_enabled():
        evidence("shortlist_decision", candidates=[
            dict(evidence_source(source), reason="shortlist_limit") for source in ordered[limit:]
        ])
    return ordered[:limit]


def matches_year(question: str, *texts: str) -> bool:
    expected = ASKED_SCHOOL_YEAR.search(question)
    return not expected or expected.groups() in YEAR_RANGE.findall(" ".join(texts))


def grounded_answer(question: str, attachments: list[dict], matches: list[dict],
                    ollama: OllamaService, recall=None, *, hybrid: bool = False,
                    repo: ChatRepository | None = None, depth: str = "normal") -> DocumentChatResponse:
    attachments = [item for item in attachments if matches_year(question, item["filename"], item["heading"])]
    original = matches
    matches = [item for item in matches if matches_year(question, item["source"], item.get("heading") or "",
                                                       item["context"], item["text"])]
    if debug_enabled() and len(original) != len(matches):
        retained = {row["chunk_id"] for row in matches}
        evidence("shortlist_decision", candidates=[
            {"chunk_id": row["chunk_id"], "reason": "school_year_scope"}
            for row in original if row["chunk_id"] not in retained
        ])
    if table := table_answer(question, attachments, matches, repo):
        return table
    if repo is not None and (outline := answer_outline(repo, question, attachments, matches)):
        return assess_evidence(outline, question, "supported",
                               "Các đề mục được đối chiếu nguyên văn với tài liệu đúng phạm vi.")
    scopes = score_scopes(question)
    if scopes and not is_summary_request(question):
        rows = [{"source": item["filename"], "heading": item["heading"], "text": chunk.text,
                 "page": chunk.page, "page_end": chunk.page_end, "document_id": item["document_id"],
                 "document_revision": item["revision"], "processing_key": item["processing_key"]}
                for item in attachments for chunk in item["chunks"]]
        return answer_scoped_scores(question, scopes, [*matches, *rows])
    plan = comparison_for(question) if not is_summary_request(question) else None
    if plan:
        results = []
        for side, entity in enumerate(plan.entities):
            subquestion = plan.requirement(side) if any(plan.attributes) else f"{plan.metric} cua {entity} la gi?"
            saved = recall(subquestion) if recall else matches
            saved = [row for row in saved if matches_year(question, row["source"], row.get("heading") or "", row["text"])]
            ranked = match_sources(subquestion,attachments,saved,hybrid=hybrid,limit=LIMITS[depth])
            candidates = scoped_candidates(plan,side,select_depth(repo,subquestion,ranked,attachments,depth))
            result = numeric_evidence(candidates, currency=bool(plan.attributes[side])) if plan.operation != "collect" else None
            if result is None or (result.answer == NO_EVIDENCE and plan.operation in {"compare", "difference"}
                                  and not any(plan.attributes)):
                result = answer_from_sources(subquestion, candidates, ollama)
            results.append(result)
        return combine_evidence(plan, results)
    if attachments and full_request(question):
        return full_answer(repo, question, attachments, ollama)
    ranked = match_sources(question,attachments,matches,hybrid=hybrid,limit=LIMITS[depth])
    shortlist = select_depth(repo,question,ranked,attachments,depth)
    if scope := fee_scope(question):
        candidates = fee_candidates(*scope, shortlist)
        reply = numeric_evidence(candidates, currency=True)
        evidence("verified", method="scoped_fee", status="accepted" if reply.sources else "failed",
                 candidates=[evidence_source(source) for source in reply.sources])
        return reply if reply.evidence else assess_evidence(
            reply, question, "supported" if reply.sources else "missing",
            "Đã đối chiếu loại phí và đối tượng." if reply.sources else "Chưa xác minh được loại phí và đối tượng.")
    if len(identifier_keys(question)) == 1:
        shortlisted = {source.chunk_id for source in shortlist}
        extra = [
            DocumentSource(filename=row["source"], excerpt=row["text"], page=row["page"], page_end=row["page_end"],
                           context=f"{row['source']} {row['context']}", chunk_id=row["chunk_id"],
                           memory_id=row["memory_id"], processing_key=row["processing_key"])
            for row in matches[:24] if row["chunk_id"] not in shortlisted
        ]
        return answer_from_sources(question, shortlist, ollama, fact_pool=extra)
    return answer_from_sources(question, shortlist, ollama)


def apply_search_status(reply: DocumentChatResponse, statuses: list[dict]) -> None:
    if statuses:
        state = min(statuses, key=lambda status: ("keyword", "partial", "hybrid").index(status["mode"]))
        reply.search_status, reply.search_notice = state["mode"], state["reason"]


def document_answer(question: str, attachment: dict, ollama: OllamaService,
                    semantic: SemanticSearch, requirements: list[str] | None = None) -> DocumentChatResponse:
    if attachment["review_reason"]:
        reply = DocumentChatResponse(answer=f"Tài liệu cần kiểm tra. {attachment['review_reason']}")
        return assess_evidence(reply, question, "missing", attachment["review_reason"])
    statuses = []

    def recall(text: str):
        rows, status = semantic.recall(text, search_terms(text), {attachment["processing_key"]})
        statuses.append(status)
        return rows

    with memory_lock:
        current = read_attachment(semantic.memory.chat, attachment["document_id"], attachment["filename"])
        if (current["revision"], current["processing_key"]) != (attachment["revision"], attachment["processing_key"]):
            evidence("source_decision", reason="revision_mismatch", document_id=attachment["document_id"],
                     expected_revision=attachment["revision"], actual_revision=current["revision"])
            raise RepositoryError("Tệp đã thay đổi. Hãy gửi lại câu hỏi.", 409)
        if current["review_reason"]:
            reply = DocumentChatResponse(answer=f"Tài liệu cần kiểm tra. {current['review_reason']}")
            return assess_evidence(reply, question, "missing", current["review_reason"])
        revision = semantic.memory.current_revision()
    reply = answer_requirements(semantic.memory.chat, question, [current], ollama, recall, statuses, requirements)
    with memory_lock:
        if semantic.memory.current_revision() != revision:
            raise RepositoryError("Nguồn vừa thay đổi. Hãy gửi lại câu hỏi.", 409)
        with semantic.memory.chat.connect() as db:
            semantic.memory.check_attachments(db, [current])
    apply_search_status(reply, statuses)
    if notice := current["extraction_warning"]:
        reply.search_notice = "\n".join(filter(None, (reply.search_notice, notice)))
    return reply


def answer_requirements(repo: ChatRepository, question: str, attachments: list[dict], ollama: OllamaService,
                        recall, statuses: list[dict], requirements: list[str] | None = None, *,
                        routes: list[str] | None = None, depth: str = "normal") -> DocumentChatResponse:
    parts = requirements or evidence_questions(question)
    if debug_enabled():
        event("evidence_input", parts=parts, documents=[
            {"id": item["document_id"], "revision": item["revision"]} for item in attachments
        ])
    answers = []
    for part, route in zip(parts, routes or ["memory"] * len(parts), strict=True):
        evidence("requirement", start="requirement", question=part, route=route)
        if route == "clarify":
            message = "Bạn có thể nói rõ đối tượng và phạm vi cần trả lời không?"
            answer = DocumentChatResponse(answer=message, clarification=message, answer_origin="insufficient")
            answers.append(assess_evidence(answer, part, "missing", message))
            continue
        matches = [] if attachments and full_request(part) else recall(part)
        event("requirement_retrieval", requirement=part, candidates=len(matches))
        hybrid = bool(statuses) and statuses[-1]["mode"] != "keyword"
        version = statuses[-1]["model_version"] if hybrid else None
        answer = grounded_answer(part, attachments, matches, ollama, recall, hybrid=hybrid, repo=repo,depth=depth)
        anchors = shared_scope_terms(part) if len(parts) > 1 else None
        if anchors and answer.evidence and answer.evidence.status == "sufficient" and all(
            source.quote for source in answer.sources
        ):
            attribute, owner = anchors
            if not any(
                len(attribute & set(normalized_words(source.quote))) >= (len(attribute) + 1) // 2
                and owner <= set(normalized_words(f"{source.context} {source.filename} {source.excerpt}"))
                for source in answer.sources
            ):
                event("evidence_rejected", reason="requirement_scope_or_attribute_missing", requirement=part)
                if debug_enabled():
                    evidence("aggregation", reason="requirement_scope_or_attribute_missing", candidates=[
                        {"chunk_id": source.chunk_id, "reason": "aggregation_removed"} for source in answer.sources
                    ])
                answer = assess_evidence(DocumentChatResponse(answer=NO_EVIDENCE), part, "missing",
                                         "Câu trích chưa xác minh được đúng thuộc tính và phạm vi của vế này.")
        if answer.evidence and answer.evidence.status == "sufficient":
            answer.evidence.relevance = relevance_for(part, answer.sources, matches, version)
        if debug_enabled() and answer.evidence:
            event("evidence_result", findings=[finding.model_dump() for finding in answer.evidence.findings])
            evidence("requirement_result", findings=[finding.model_dump() for finding in answer.evidence.findings],
                     candidates=[evidence_source(source) for source in answer.sources])
            link_requirement_sources(answer.sources)
        answer.answer_origin = "memory" if answer.sources and answer.evidence.status == "sufficient" else "insufficient"
        answers.append(answer)
    if len(answers) == 1:
        reply = answers[0]
    else:
        grounded = [answer for answer in answers if answer.evidence]
        mixed = bool(grounded) and any(answer.answer_origin == "qwen" for answer in answers)
        labels = {"memory": "Memory", "qwen": "Kiến thức chung Qwen", "insufficient": "Thiếu căn cứ tài liệu"}
        reply = DocumentChatResponse(
            answer="\n\n".join(f"{part}\n" + (f"[{labels[answer.answer_origin]}]\n" if mixed else "") + answer.answer
                              for part, answer in zip(parts, answers)),
            sources=[source for answer in grounded for source in answer.sources],
            clarification="\n".join(f"{part} — {answer.clarification}" for part, answer in zip(parts, answers)
                                    if answer.clarification) or None,
            answer_origin="mixed" if mixed else "qwen" if not grounded else
                          "memory" if all(answer.answer_origin=="memory" for answer in grounded) else "insufficient",
        )
        if grounded:
            reply.evidence = EvidenceAssessment.from_findings([item for answer in grounded for item in answer.evidence.findings])
            relevance = {answer.evidence.relevance for answer in grounded}
            if len(relevance) == 1 and reply.evidence.status == "sufficient":
                reply.evidence.relevance = relevance.pop()
    identify_sources(repo, reply.sources, attachments)
    return reply


def identify_sources(repo: ChatRepository, sources: list[DocumentSource], attachments: list[dict]) -> None:
    if not sources:
        return
    ids = {source.memory_id for source in sources if source.memory_id is not None}
    with repo.connect() as db:
        rows = db.execute("""SELECT i.id, i.processing_key, d.id AS document_id, d.revision, d.filename
            FROM memory_items i LEFT JOIN documents d ON d.id = (
                SELECT min(id) FROM documents WHERE processing_key = i.processing_key
            ) WHERE i.id IN (SELECT value FROM json_each(?))""", (json.dumps(sorted(ids)),))
        memory = {row["id"]: row for row in rows}
    for source in sources:
        if row := memory.get(source.memory_id):
            source.processing_key = row["processing_key"]
            source.document_id = row["document_id"]
            source.document_revision = row["revision"]
            if row["filename"]:
                source.filename = row["filename"]
        elif source.document_id is None and (
            attachment := next((item for item in attachments if item["filename"] == source.filename), None)
        ):
            source.processing_key = attachment["processing_key"]
            source.document_id = attachment["document_id"]
            source.document_revision = attachment["revision"]


def save_grounded_turn(memory: MemoryRepository, ollama: OllamaService,
                       conversation_id: int, question: str, mode: str, attachments: list[dict],
                       warnings: list[str], semantic: SemanticSearch | None, cache: SemanticCache | None = None,
                       pinned_ids: list[int] | None = None, requested_depth: str | None = None
                       ) -> tuple[DocumentChatResponse, bool, list[dict], RuleEnforcement]:
    trusted = [item for item in attachments if not item["review_reason"]]
    repo = memory.chat
    original, style_override = one_turn(question)
    plan = detect(original)
    for _ in range(2):
        request = classify(original)
        next_table = None
        reply = None
        with memory_lock:
            if attachments:
                with memory.chat.connect() as db:
                    memory.check_attachments(db, attachments)
            revision = memory.current_revision()
        rules = AppliedRules(*RuleRepository(repo).snapshot(conversation_id))
        rules.snapshot_trace()
        guard = RuleEnforcement(rules, ollama)
        public_attachments = guard.attachments(attachments)
        selected_mode = "selected" if attachments else "grounded"
        previous = repo.last_turn(conversation_id) if request.kind != "NEW_QUESTION" else None
        prior_mode = repo.latest_question_mode(conversation_id)
        scope = {"documents":[[item["document_id"], item["revision"]] for item in attachments],
                 "pins":pinned_ids or []}
        session, table_version = table_session.load_session(repo, conversation_id, scope, revision, rules.revision)
        editing = bool(session and plan.command)
        computing = bool((plan.compute and len(plan.years) == 2) or
                         ("sources" in plan.operations and "table" in plan.operations and plan.years))
        if editing:
            request = Request("TRANSFORM" if plan.command not in {"add", "compare"} else "FOLLOW_UP", "ask")
        if (request.action == "table" and any(c.table_row for doc in trusted for c in doc["chunks"])
                and (not previous or json.loads(previous["scope_json"] or "[]") != scope)):
            # An initial table command with a file refers to that file, not an unrelated prior turn.
            request, previous = Request(), None
        event("query_plan", operations=plan.operations, command=plan.command, editing=editing, years=plan.years)
        state = dict(kind=request.kind, action=plan.command if editing else request.action,
                     table_version=table_version, scope=scope,
                     reference_id=previous["id"] if previous else None)
        event("conversation_intent", **state, requested_mode=mode)
        if debug_enabled():
            event("mode", requested=mode, selected=selected_mode, prior=prior_mode, memory_revision=revision,
                  rule_revision=rules.revision, rules=[
                      {"id": rule["id"], "kind": rule["kind"], "value": rule["value"]} for rule in rules.rules
                  ])
        input_denial = guard.denied(question, "input", "question")
        reusable = None
        safe_parts = guard.allowed_parts(original) if input_denial else []
        if input_denial and not safe_parts:
            event("rule_decision", decision="block_topic_before_context")
            intent = None
            reply = guard.refusal(input_denial)
        elif not editing and plan.command in {"remove", "restore", "undo", "sort"} and not computing:
            intent = None
            reply = missing("Chưa có bảng hợp lệ trong phạm vi này. Hãy chọn tài liệu và lập lại bảng.", clarify=True)
        elif not original:
            intent = None
            message = "Bạn muốn hỏi nội dung gì trong lượt này?"
            reply = DocumentChatResponse(answer=message, clarification=message, answer_origin="insufficient")
        elif safe_parts:
            intent = None
            guard.withheld = True
        elif request.action != "ask":
            intent = None
            if request.action == "guess":
                reply = missing("Mình không thể đoán thông tin chưa được tài liệu xác nhận. Bạn có thể bổ sung nguồn để mình kiểm tra.")
            elif previous is None:
                reply = missing("Bạn muốn mình làm rõ câu hỏi hoặc tài liệu nào?", clarify=True)
            else:
                reusable = previous_evidence(repo, previous, revision, rules.revision, scope)
                original = previous["intent"] or previous["question"]
                if not reusable:
                    reply = missing("Lượt trước chưa có bằng chứng hợp lệ trong phạm vi hiện tại. Bạn hãy hỏi lại với tài liệu cần dùng.", clarify=True)
                elif request.action == "why":
                    original = "Tài liệu giải thích nguyên nhân nào cho nội dung sau? " + original
                    reusable = None
                event("conversation_reference", question=original, reusable=bool(reusable))
        else:
            direct = editing or computing or table_request(original) or (attachments and full_request(original))
            intent = None if direct else interpret(repo, ollama, conversation_id, original, revision)
            if intent is not None:
                event("context_result", question=intent.question, parts=intent.requirements,
                      clarification=intent.clarification)
            if intent and intent.clarification:
                reply = DocumentChatResponse(answer=intent.clarification, clarification=intent.clarification,
                                             answer_origin="insufficient")
        if reply is not None:
            if not guard.withheld:
                reply = guard.output(reply)
            try:
                memory.save_turn(conversation_id,question,reply,public_attachments,revision,rule_revision=rules.revision,
                                 context_mode="grounded",operational=reply.answer_origin=="system",
                                 checked_attachments=attachments, turn_context=state)
                return reply, False, public_attachments, guard
            except RepositoryError as error:
                if error.status_code != 409:
                    raise
                continue
        effective = "\n".join(safe_parts) if safe_parts else intent.question if intent else original
        evidence("rule_context", question=effective,
                 status="resolved" if intent and effective != original else
                 "unchanged" if intent else "split" if safe_parts else "not_run")
        restricted = rules.topics(ollama, effective, "require_sources", stage="context", payload="source_requirement")
        parts = safe_parts or ([effective] if editing or computing or (attachments and full_request(effective)) else []) or (intent.requirements if intent else []) or (
            evidence_questions(effective)
        )
        context_denial = guard.denied(effective, "context", "resolved_question") if effective != question else input_denial
        allowed = [part for index, part in enumerate(parts, 1)
                   if not guard.denied(part, "requirement", "question_part", index)
                   and not guard.denied_calculation_operand(part, index)]
        if len(allowed) != len(parts) and len(independent_rule_requirements(original)) <= 1:
            allowed = []
        if context_denial and len(allowed) == len(parts):
            allowed = []
        if not allowed:
            event("rule_decision", decision="block_topic_after_context")
            try:
                reply = guard.refusal(context_denial or guard.denied(parts[0], "requirement", "question_part", 1)
                                      or guard.denied_calculation_operand(parts[0], 1))
                memory.save_turn(conversation_id,question,reply,public_attachments,revision,rule_revision=rules.revision,
                                 operational=True, checked_attachments=attachments)
                return reply, False, public_attachments, guard
            except RepositoryError as error:
                if error.status_code != 409:
                    raise
                continue
        partial_policy = guard.withheld or len(allowed) != len(parts)
        if partial_policy:
            parts = allowed
            effective = "\n".join(parts)
        restricted = restricted or any(rules.topics(ollama, part, "require_sources", stage="requirement",
                                                    payload="source_requirement", requirement=index)
                                       for index, part in enumerate(parts, 1))
        routes = ["memory"] * len(parts)
        if debug_enabled():
            event("query_classification", taxonomy_version=TAXONOMY_VERSION,
                  requirements=[{"text": part, "domains": classify_query(part)} for part in parts])
        event("routing", effective_question=effective, parts=parts, routes=routes, require_sources=restricted)
        evidence("routing", normalized_question=unicodedata.normalize("NFC", question),
                 effective_question=effective, requirements=parts, routes=routes, source_mode=selected_mode)
        search = semantic.status() if semantic else None
        generator, embedding_model = cache.models() if (
            request.kind == "NEW_QUESTION" and cache and search and not warnings and cacheable(effective)
        ) else (None, None)
        style = style_override or rules.style
        depth = resolve_depth(request,requested_depth,style_override,style)
        deps = {"owner": getattr(repo, "user_id", None),
                "conversation_id":conversation_id,"memory_revision":revision,"rule_revision":rules.revision,
                "generation":search["generation"] if search else None,"embedding_model":embedding_model,
                "generation_model":generator,"mode":mode,"routes":routes,"style":style,"policy":POLICY,
                "presentation":3,"depth":depth,
                "retrieval":answer_cache_key("", "", 0),
                "attachments":[(item["document_id"],item["revision"],item["filename"]) for item in attachments]}
        document_revisions = scope["documents"]
        if not attachments:
            with repo.connect() as db:
                document_revisions = [list(row) for row in db.execute("""SELECT d.id,d.revision FROM documents d
                    JOIN memory_items i USING(processing_key) ORDER BY d.id""")]
        deps.update(output_format="table" if "table" in plan.operations else "text",
                    detail_level="detailed" if "detail" in plan.operations else depth,
                    operations=list(plan.operations), include_sources="sources" in plan.operations,
                    document_revisions=document_revisions,
                    context_signature=table_session.signature(session) if editing else "")
        cache_partition = partition(deps)
        exact_key = answer_cache_key(effective, json.dumps([cache_partition,parts], ensure_ascii=False), revision)
        can_exact = bool(not editing and request.kind == "NEW_QUESTION" and not partial_policy
                         and generator and embedding_model and search and "clarify" not in routes)
        can_semantic = bool(can_exact and cache and search["mode"]=="hybrid" and len(parts)==1 and
                            effective==original==question and not attachments and prior_mode!="normal")
        semantic_deps = dict(deps, shareable=bool(can_semantic and not rules.rules and not style_override))
        cache_trace = {}
        lookup_start = perf_counter()
        reply = None
        cache_kind = None
        query_vectors = {}
        if reusable and not partial_policy and request.action != "expand":
            reply = reusable
            event("answer_route", decision="reuse_verified_evidence", action=request.action)
        if can_exact:
            try:
                if cached := memory.cached(conversation_id,exact_key):
                    cached_reply = DocumentChatResponse.model_validate_json(cached)
                    with repo.connect() as db:
                        if (cached_reply.answer_origin=="memory" and cached_reply.evidence and
                            cached_reply.evidence.status=="sufficient" and sources_live(db,cached_reply)):
                            reply,cache_kind = cached_reply,"exact"
            except (sqlite3.DatabaseError,ValidationError):
                logger.warning("Could not read exact cache", exc_info=True)
                event("exact_cache_lookup", status="failed")
        if reply is None and can_semantic:
            reply, vector = cache.lookup(effective,semantic_deps,embedding_model,cache_trace)
            if vector:
                query_vectors[vector[0],effective] = vector[1]
            if reply is not None and "table" in plan.operations and not any(
                    b["type"] == "table" for b in reply.blocks):
                event("semantic_cache_rejected", reason="output_format_mismatch")
                reply = None
            if reply is not None:
                cache_kind = "semantic"
        lookup_ms = (perf_counter() - lookup_start) * 1000
        hints = cache_trace.pop("evidence_rows", [])
        event("cache_lookup", exact_checked=can_exact, semantic_checked=can_semantic and cache_kind != "exact",
              hit=cache_kind, lookup_ms=lookup_ms, **cache_trace)
        evidence("rule_cache", dependencies=deps, hit=cache_kind, partial=partial_policy,
                 exact_checked=can_exact, semantic_checked=can_semantic and cache_kind != "exact",
                 reason="partial_requirements" if partial_policy else "ineligible" if not can_exact else None)
        write_exact = None
        rag_ms = None
        if reply is None:
            rag_start = perf_counter()
            statuses = []
            keys = {item["processing_key"] for item in trusted} if selected_mode=="selected" else None

            def recall(text: str):
                terms = search_terms(text)
                if score_scopes(text):
                    terms |= {"diem", "hoc", "tap", "trung", "binh"}
                if semantic:
                    rows,status = semantic.recall(text,terms,keys,query_vectors=query_vectors)
                    if hints and text == effective and keys is None and status["mode"] == "hybrid":
                        seen = {row["chunk_id"] for row in rows}
                        extra = [row for row in hints if row["chunk_id"] not in seen]
                        rows = [*rows, *extra]
                        cache_trace["evidence_added"] = len(extra)
                    statuses.append(status)
                    return rows
                evidence("retrieval", start="retrieval", question=text)
                rows = memory.recall(terms,keys)[1]
                if debug_enabled():
                    evidence("retrieval_config", config={"index_mode": "keyword",
                                                        "scope": "selected" if keys is not None else "owner"})
                    evidence("keyword", count=len(rows), candidates=trace_candidates(rows, "keyword_rank"))
                return rows

            if (editing or computing) and not partial_policy and (trusted or not attachments):
                reply, next_table = table_session.execute(
                    repo, session if editing else {}, scope, revision, rules.revision, trusted, recall,
                    original, plan, lambda sources: identify_sources(repo, sources, trusted), ollama,
                    mode == "grounded")
                if next_table and not editing:
                    reply.table_data = next_table["active_table"]
            if reply is None:
                reply = answer_requirements(repo,effective,trusted,ollama,recall,statuses,parts,routes=routes,depth=depth)
            if reusable and not partial_policy and request.action == "expand" and not reply.sources:
                reply = reusable
            apply_search_status(reply,statuses)
            if not reply.blocks and reply.answer_origin=="memory" and style == STYLES["bullets"]:
                reply.answer = "\n".join(line if line.startswith(("- ", "• ")) else f"• {line}"
                                          for line in reply.answer.splitlines() if line.strip())
            if can_exact and reply.answer_origin=="memory" and reply.search_status=="hybrid":
                write_exact = exact_key
        if not cache_kind and not partial_policy:
            presentation = request
            if request.action == "ask" and table_request(original):
                presentation = Request("TRANSFORM", "table")
            elif request.action == "ask" and depth == "detailed" and not reply.blocks:
                presentation = Request("TRANSFORM","expand")
            # Leave arithmetic, comparisons and multi-part conclusions to their verified renderers.
            plain = (len(parts)==1 and not comparison_for(effective) and not score_scopes(effective)
                     and not fee_scope(effective) and not full_request(effective))
            if (not reply.blocks and presentation.action != "table" and mode != "grounded"
                    and plain and request.action in {"ask","expand","summary"}):
                reply = generate(repo,ollama,effective,reply,depth,bullets=style==STYLES["bullets"])
            else:
                reply = render(reply, presentation, verbatim=mode=="grounded")
            if reply.answer == NO_EVIDENCE:
                reason = "no_verified_evidence"
                if attachments and not trusted:
                    reason = "unreadable"
                    reply.answer = "Tài liệu được chọn cần kiểm tra chất lượng trước khi dùng làm nguồn."
                elif not attachments and search and not search.get("total_chunks", 1):
                    reason = "empty_memory"
                    reply.answer = "Memory chưa có nội dung có thể tra cứu. Hãy thêm tài liệu trước."
                elif search and search["mode"] == "partial":
                    reason = "indexing"
                    reply.answer = "Chưa tìm được căn cứ trong các đoạn đã lập chỉ mục. Một số đoạn vẫn đang được xử lý."
                else:
                    reply.answer = "Chưa tìm thấy bằng chứng trả lời câu hỏi này trong " + ("tài liệu đã chọn." if attachments else "Memory.")
                event("insufficient_evidence", reason=reason)
        if write_exact:
            rag_ms = (perf_counter() - rag_start) * 1000
        if warnings:
            reply.answer += "\n\nCảnh báo xử lý tài liệu.\n" + "\n".join(warnings)
        reply.interpreted_question = effective if effective != question and not partial_policy else None
        reply = guard.output(reply, allow_partial=allows_rule_filtering(effective) or len(parts) > 1)
        if partial_policy and reply.answer_origin != "system" and (reply.answer_origin != "insufficient" or reply.sources):
            reply.answer = f"{PARTIAL_NOTICE}\n\n{reply.answer}"
            reply.answer_origin = "mixed"
        if reply.blocks and markdown(reply.blocks) != reply.answer:
            # Never expose pre-filter content after output rules or warning changes.
            reply.blocks = []
        if not (guard.withheld or partial_policy or warnings) and reply.sources and reply.blocks:
            if not next_table and reply.table_data:
                next_table = table_session.pack({}, reply.table_data, scope, revision, rules.revision, "compare")
            state["table_session"] = next_table or table_session.seed(reply, scope, revision, rules.revision)
        else:
            reply.table_data = None
        if guard.withheld or partial_policy or reply.answer_origin == "system":
            event("rule_decision", decision="block_topic_after_answer")
            evidence("rule_cache_write", status="skipped", reason="output_withheld",
                     discarded_hit=cache_kind)
            cache_kind = write_exact = None
            cache_trace["reason"] = "output_withheld"
        if reply.answer_origin != "memory":
            write_exact = None
        if write_exact:
            with repo.connect() as db:
                if not sources_live(db, reply):
                    write_exact = None
                    evidence("rule_cache_write", status="skipped", reason="citation_not_live")
        if can_semantic and write_exact:
            with repo.connect() as db:
                eligible = sources_live(db,reply,require_chunks=True)
            if eligible:
                vector = query_vectors.get((embedding_model,effective))
                cache.remember(semantic_deps,question,effective,reply,(embedding_model,vector) if vector else None,rag_ms)
        if write_exact:
            try:
                memory.remember_exact(conversation_id,write_exact,reply,revision,rules.revision,search["generation"],
                                      debug_metadata=(effective, deps) if debug_enabled() else None)
            except (sqlite3.DatabaseError,RepositoryError):
                logger.debug("Exact cache write skipped", exc_info=True)
        reply.cache_kind = cache_kind
        if rules.rules:
            evidence("rule_final", origin=reply.answer_origin, revision=rules.revision, partial=partial_policy or guard.withheld)
        try:
            memory.save_turn(conversation_id,question,reply,public_attachments,revision if search or reply.answer_origin!="qwen" else None,
                context_mode="normal" if reply.answer_origin=="qwen" else "grounded",
                rule_revision=rules.revision,search_generation=search["generation"] if cache_kind else None,
                operational=reply.answer_origin=="system", checked_attachments=attachments, turn_context=state)
            if can_exact:
                cache.record(deps,effective,exact_key,cache_kind,cache_trace,lookup_ms,rag_ms if write_exact else None)
            return reply, bool(cache_kind), public_attachments, guard
        except RepositoryError as error:
            if error.status_code != 409:
                raise
    raise RepositoryError("Memory tiếp tục thay đổi. Hãy gửi lại câu hỏi.", 409)


def send_turn(repo: ChatRepository, ollama: OllamaService, conversation_id: int, question: str,
              mode: str, uploads: Iterable[tuple[str, bytes]], document_ids: list[int],
              *, semantic: SemanticSearch | None = None, cache: SemanticCache | None = None,
              local_configuration: bool = False, file_only: bool = False, depth: str | None = None) -> SavedReply:
    context = repo.get_chat_context(conversation_id)
    memory = MemoryRepository(repo)
    control = chat_command(RuleRepository(repo),ollama,conversation_id,question,allowed=local_configuration,
                           attachments=bool(uploads or document_ids))
    if control is None and re.match(r"^(?:hãy\s+)?(?:quên|xóa)\s+(?:mục\s+)?memory\b",question,re.I):
        match = re.fullmatch(r"(?:hãy\s+)?(?:quên|xóa)\s+(?:mục\s+)?memory\s+#?(\d+)[.!]?",question,re.I)
        if not local_configuration:
            raise RepositoryError("Cần quyền thao tác cục bộ để quên Memory.",403)
        if match and not (uploads or document_ids):
            memory.forget(int(match[1]))
            control = f"Đã quên mục Memory #{match[1]} trong truy xuất tài liệu."
        else:
            control = "Hãy nêu ID mục Memory cần quên và gửi lệnh riêng."
    if control is not None:
        policy = AppliedRules(*RuleRepository(repo).snapshot(conversation_id))
        policy.snapshot_trace()
        reply = RuleEnforcement(policy, ollama).output(DocumentChatResponse(answer=control, answer_origin="system"))
        memory.save_turn(conversation_id, question, reply, [], operational=True, rule_revision=policy.revision)
        return SavedReply(answer=reply.answer, answer_origin="system")
    note = NOTE_COMMAND.fullmatch(question)
    wants_learn = FILE_COMMAND.fullmatch(question) is not None
    wants_read = READ_COMMAND.fullmatch(" ".join(normalized_words(question))) is not None
    uploads = list(uploads)
    pinned = []
    if not (note or wants_learn or file_only):
        with repo.connect() as db:
            pins = repo.pins(db, conversation_id)
        pinned = [item["document_id"] for item in pins]
        if not pinned and context["document_id"]:
            pinned = [context["document_id"]]
        if not uploads and not document_ids and (classify(question).kind != "NEW_QUESTION" or detect(question).command):
            prior = repo.last_turn(conversation_id)
            if prior and prior["scope_json"]:
                previous_scope = json.loads(prior["scope_json"])
                if previous_scope["pins"] == pinned:
                    document_ids = [doc for doc,_ in previous_scope["documents"]]
        document_ids = list(dict.fromkeys([*pinned,*document_ids]))
        if len(document_ids) + len(uploads) > MAX_FILES:
            raise ValueError("Tổng số tài liệu ghim và đính kèm vượt quá 50.")
        event("document_scope", pinned=pinned, selected=document_ids)
    if not uploads and not document_ids and full_request(question) and not (note or wants_read or wants_learn):
        # Only expand unambiguous references to learned documents in this account.
        library = [item for item in repo.list_documents() if item["memory_id"] is not None]
        named = [item["id"] for item in library if item["filename"].casefold() in question.casefold()]
        if named and len(named) <= MAX_FILES:
            document_ids = named
        elif len(library) == 1 and re.search(r"\b(tai lieu|tep|file|document)\b", " ".join(normalized_words(question))):
            document_ids = [library[0]["id"]]
    if note and not note[1].strip():
        raise ValueError("Hãy viết nội dung muốn ghi nhớ sau lệnh.")
    if wants_learn and not (uploads or document_ids):
        raise ValueError("Chưa học được. Hãy đính kèm tài liệu cùng lệnh học.")
    if wants_read and not (uploads or document_ids):
        raise ValueError("Hãy đính kèm tệp cần đọc.")

    attachments = [read_attachment(repo, document_id, full_text=wants_read)
                   for document_id in dict.fromkeys(document_ids)]
    uploaded_memory_ids = []
    duplicates = []
    for filename, content in uploads:
        stored = store_document(repo, filename, content, reuse=True, learn=file_only or not wants_learn,
                                conversation_id=conversation_id)
        if stored.get("memory_id") is not None:
            uploaded_memory_ids.append(stored["memory_id"])
        if stored["operation"] == "duplicate":
            duplicates.append(filename)
        attachment = read_attachment(repo, stored["id"], filename, full_text=wants_read)
        attachment["review_reason"] = stored["review_reason"] or attachment["review_reason"]
        if not any(item["document_id"] == attachment["document_id"] and item["filename"] == filename for item in attachments):
            attachments.append(attachment)

    learned = []
    warnings = [f"{item['filename']} — {warning}" for item in attachments
                if (warning := item["review_reason"] or item["extraction_warning"])]
    if wants_learn:
        learned = [document_memory_item(item["filename"], item["processing_key"], item["chunks"],
                                        item["review_reason"]) for item in attachments]
    if note:
        body = note[1].strip()
        if not any(character.isalnum() for character in body):
            raise ValueError("Nội dung ghi nhớ cần có chữ hoặc số.")
        learned.append(memory_entry(f"Hội thoại #{conversation_id}", "note", body, split_text(body)))

    cached = False
    documents = []
    grounded = not (wants_learn or learned or wants_read)
    if grounded:
        reply, cached, public_attachments, guard = save_grounded_turn(memory, ollama, conversation_id, question, mode,
                                                              attachments, warnings, semantic,cache,pinned,depth)
    else:
        policy = AppliedRules(*RuleRepository(repo).snapshot(conversation_id))
        policy.snapshot_trace()
        guard = RuleEnforcement(policy, ollama)
        public_attachments = guard.attachments(attachments)
        if wants_read:
            documents = [DocumentRead(filename=item["filename"], sections=item["sections"],
                                      review_reason=item["review_reason"] or item["extraction_warning"])
                         for item in attachments]
            reply = guard.output(SavedReply(answer="", read_documents=documents))
            documents = reply.read_documents
        else:
            reply = DocumentChatResponse(answer="\n".join(warnings))
            if not learned:
                reply = guard.output(reply)
        with (memory_lock if learned else nullcontext()):
            reply = memory.save_turn(conversation_id, question, reply, public_attachments, learned=learned,
                                     read_documents=documents, operational=True, rule_revision=policy.revision,
                                     output_gate=guard.output, checked_attachments=attachments)
        if policy.rules:
            evidence("rule_final", origin=reply.answer_origin, revision=policy.revision, partial=False)
    if semantic and (learned or uploaded_memory_ids):
        with repo.connect() as db:
            items = list(db.execute("""SELECT id, source, review_reason FROM memory_items
                WHERE id IN (SELECT value FROM json_each(?)) OR fingerprint IN (SELECT value FROM json_each(?))""",
                (json.dumps(uploaded_memory_ids), json.dumps([item["fingerprint"] for item in learned]))))
        _, counts = semantic.snapshot()
        pending = [row["source"] for row in items if not row["review_reason"]
                   and semantic.item_status(dict(row, status="learned"), counts)["index_status"] != "ready"]
    else:
        pending = []
    pending = guard.filenames(pending, "indexing_documents")
    duplicates = guard.filenames(duplicates, "duplicate_documents")
    with repo.connect() as db:
        RuleRepository.check_revision(db, guard.policy.revision)
    return SavedReply(answer=reply.answer, blocks=reply.blocks, sources=reply.sources, attachments=public_attachments, cached=cached,
                      read_documents=documents, search_status=reply.search_status, search_notice=reply.search_notice,
                      indexing_documents=pending, duplicate_documents=duplicates,
                      evidence=reply.evidence, clarification=reply.clarification,
                      interpreted_question=reply.interpreted_question,answer_origin=reply.answer_origin or
                      ("system" if not grounded else None),cache_kind=reply.cache_kind)
