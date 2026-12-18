import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from pathlib import PurePosixPath
from textwrap import wrap

from pydantic import ValidationError

from app.models.chat import DocumentChatResponse, DocumentSource, EvidenceAssessment, EvidenceFinding, EvidenceReply
from app.services.document_chunks import CHUNK_CHARS, SENTENCE_BREAK, DocumentChunk, split_document
from app.services.ollama_service import OllamaError, OllamaService
from app.services.developer_debug import enabled as debug_enabled, event, evidence as trace_evidence, evidence_source
from app.services.evidence_facts import (
    OVERVIEW, attributes_for, clauses, fold, identifier_keys, independent_sources, requested_fact_attributes,
    verified_object_answer,
)
from app.services.evidence_units import QUANTITY_IN_SENTENCE, normalized_quantity
from app.services.pdf_reader import read_pdf
from app.services.word_reader import read_docx, read_legacy_doc

MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_TEXT_CHARS = 250_000
MAX_PDF_PAGES = 60
MAX_CANDIDATES = 5
EVIDENCE_BATCH_SIZE = 8
RETRY_SIMILARITY = 0.54
QUOTE_SUPPORT_SIMILARITY = 0.48
MIN_COVERAGE_TERMS = 4
MIN_FOCUSED_TERMS = 3
COVERAGE_DENOMINATOR = 2
DOCUMENT_EXTENSIONS = {".md", ".pdf", ".doc", ".docx"}
# Tăng phiên bản khi cách đọc hoặc cách chia đoạn thay đổi.
EXTRACTION_VERSION = "extraction-9"
RETRIEVAL_VERSION = "hybrid-12-full-analysis"
NO_EVIDENCE = "Không đủ thông tin trong tài liệu để trả lời câu hỏi này."
CALENDAR_YEAR = re.compile(r"\b(?:nam|year) (20\d{2})\b")
CLOCK = r"(\d{1,2})(?::([0-5]\d)|\s+(?:giờ|gio)(?:\s+([0-5]?\d)\s+phút)?)"
REQUESTED_CLOCK = re.compile(r"\b(?:đến|den|until)\s+" + CLOCK + r"(?!\d)", re.I)
NARROW_ATTRIBUTES = re.compile(r"\b(?:rut tien mat|cash withdrawal|withdraw cash|ma mo (?:ket|cua)|"
                               r"(?:safe|door) access code|cpu .{0,24} loi|cpu cores)\b")
DURATION_QUESTION = re.compile(r"(?P<subject>.+?) (?:keo dai|mat) (?:trong )?(?:bao lau|bao nhieu thoi gian)")
DURATION_PREDICATE = re.compile(r"(?P<subject>.+?) (?:keo dai|mat)(?: (?P<bound>toi da|toi thieu|it nhat|nhieu nhat))?")
DURATION_BASIS = re.compile(r"(?:cho |tren )?moi [^\W\d_]+(?: [^\W\d_]+){0,7}")
DURATION_SCOPE_WORDS = re.compile(r"\b(?:va|hoac|neu|khi|tru|ngoai|truong hop|so sanh|khong|toi|ban)\b")
DURATION_GROUPS = {"seconds", "days", "months"}
DURATION_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+(?=[^\W\d_]|[-+*•–—])")
PROCESSING_REQUEST = re.compile(r"thoi gian xu ly ho so tai (.+?) la bao nhieu ngay(?: lam viec)?")
PROCESSING_FACT = re.compile(r"\bho so (?P<scope>.+?) (?:duoc )?xu ly trong (?P<value>\d+) ngay(?P<business> lam viec)?$")
CURRENT_CODE_REQUEST = re.compile(r"(ma [\w ]+?) (?:hien hanh|hien tai) la gi")
CODE_ASSERTION = re.compile(r"(?P<subject>.+?)\s+là\s+(?P<code>[a-z]{1,12}[-_]?\d{1,12})[.!]?$", re.I)


def explicit_evidence_scope(question: str, source: DocumentSource, excerpt: str) -> bool:
    year = CALENDAR_YEAR.search(" ".join(normalized_words(question)))
    if year:
        years = CALENDAR_YEAR.findall(" ".join(normalized_words(excerpt)))
        if not years:
            years = CALENDAR_YEAR.findall(" ".join(normalized_words(source.excerpt)))
        if not years:
            years = re.findall(r"\b20\d{2}\b", source.context)
        if set(years) != {year[1]}:
            return False
    clock = REQUESTED_CLOCK.search(question)
    if clock:
        expected = (int(clock[1]), int(clock[2] or clock[3] or 0))
        return any((int(match[1]), int(match[2] or match[3] or 0)) == expected
                   for match in re.finditer(CLOCK, excerpt, re.I))
    return True
STOP_WORDS = set(
    "ai ay bao bi bo cac cai can cho co cua da dang dau day den duoc gi hay hon khac khi "
    "la lai lam luc moi mot nao nay nhieu nhung noi o phai ra roi sao se theo thi "
    "toi tren trong tu va ve vi voi vui long biet the nao nhu hay giup minh em ban "
    "what when where which how who is are the in at for to does do can me please".split()
)


@dataclass(frozen=True)
class ProcessedDocument:
    text: str
    chunks: list[DocumentChunk]
    pages: list[str] | None = None
    report: list[dict] | None = None


def read_document(filename: str, content: bytes) -> list[DocumentChunk]:
    return process_document(filename, content).chunks


def extraction_version(extension: str) -> str:
    return EXTRACTION_VERSION


def process_document(filename: str, content: bytes) -> ProcessedDocument:
    extension = PurePosixPath(filename).suffix.lower()
    pages, report = None, None
    if extension == ".pdf":
        pages, report = read_pdf(content, MAX_PDF_PAGES, MAX_TEXT_CHARS)
        chunks = split_document(pages, report)
        text = "\n\n".join(page if not chunks or entry["status"] == "ok" else ""
                            for page, entry in zip(pages, report, strict=True))
    else:
        readers = {".md": read_markdown, ".doc": read_legacy_doc, ".docx": read_docx}
        reader = readers.get(extension)
        if reader is None:
            raise ValueError("Vui lòng chọn file .md, .pdf, .doc hoặc .docx.")
        text = reader(content)
        if len(text) > MAX_TEXT_CHARS:
            raise ValueError("Tài liệu vượt quá 250.000 ký tự.")
        chunks = split_document([text], markdown=extension == ".md")

    if not text.strip() and not (report and any(page["warning"] for page in report)):
        if extension == ".pdf":
            raise ValueError("PDF không có nội dung văn bản hoặc hình ảnh để đọc.")
        raise ValueError("Tài liệu không có nội dung văn bản.")
    return ProcessedDocument(text=text, chunks=chunks, pages=pages, report=report)


def read_markdown(content: bytes) -> str:
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise ValueError("File Markdown phải dùng mã hóa UTF-8.") from error
    if "\x00" in text:
        raise ValueError("File Markdown phải là văn bản UTF-8.")
    return text


def split_text(text: str, page: int | None = None) -> list[DocumentChunk]:
    # Giữ ranh giới đoạn rỗng. Đoạn quá dài được chia tại khoảng trắng gần nhất.
    paragraphs = re.split(r"\n[ \t]*\n", text.replace("\r\n", "\n").replace("\r", "\n"))
    chunks = []
    for paragraph in paragraphs:
        chunks.extend(
            DocumentChunk(text=part, page=page)
            for part in wrap(" ".join(paragraph.split()), width=CHUNK_CHARS)
        )
    return chunks


def normalized_words(text: str) -> list[str]:
    normalized = unicodedata.normalize("NFKD", text.casefold().replace("đ", "d"))
    plain_text = "".join(character for character in normalized if not unicodedata.combining(character))
    return re.findall(r"[^\W_]+", plain_text)


def search_terms(text: str) -> set[str]:
    return set(normalized_words(text)) - STOP_WORDS


def is_summary_request(question: str) -> bool:
    return bool(re.search(r"\b(tom tat|summary|summari[sz]e)\b", " ".join(normalized_words(question))))


def query_matches(question: str, text: str, context: str = "") -> tuple[set[str], list[str]]:
    terms = search_terms(question)
    words = normalized_words(text)
    matches = terms & set(words)
    context_words = normalized_words(context)
    for term in terms - matches:
        # Nhận dạng chữ viết tắt từ các chữ đầu của một cụm, kể cả cụm chứa số.
        if 3 <= len(term) <= 6 and any(character.isdigit() for character in term):
            initials = "".join(word[0] for word in context_words)
            if term in initials or term in context_words:
                matches.add(term)
    return matches, words


def find_relevant_chunks(question: str, chunks: list[DocumentChunk],
                         limit: int | None = MAX_CANDIDATES) -> list[DocumentChunk]:
    question_terms = search_terms(question)
    matched = [query_matches(question, chunk.text, chunk.context) for chunk in chunks]
    matches_by_chunk = [terms for terms, _ in matched]
    frequencies = Counter(word for matches in matches_by_chunk for word in matches)
    question_words = normalized_words(question)
    pairs = set(zip(question_words, question_words[1:]))
    numeric_question = bool(re.search(r"\b(bao nhieu|how many|how much|may gio|may diem)\b", " ".join(question_words)))

    def score(chunk: DocumentChunk, matches: set[str], words: list[str]) -> float:
        total = sum(1 / frequencies[word] for word in sorted(matches))
        total += 0.3 * len(pairs & set(zip(words, words[1:])))
        if numeric_question:
            body = re.sub(r"^\s*\d+(?:\.\d+)*\.?\s+", "", chunk.text)
            # Khi người dùng hỏi số, ưu tiên đoạn thực sự nêu giá trị, nhất là thang điểm/đơn vị.
            if re.search(r"\d", body):
                total += 0.7
            if re.search(r"\d+[.,/:]\d+|\d+\s*%", body):
                total += 0.4
            if words and question_words[0] == words[0] and words[0] in matches:
                total += 1.2
            if body.startswith("+ "):
                total -= 0.5
        return total
    # Từ trùng ít xuất hiện trong tài liệu được tính điểm cao hơn từ trùng ở nhiều đoạn.
    scored_chunks = [
        (score(chunk, matches, words), chunk)
        for chunk, (matches, words) in zip(chunks, matched)
        if len(matches) >= min(2, max(1, len(question_terms)))
    ]
    scored_chunks.sort(key=lambda item: item[0], reverse=True)
    return [chunk for _, chunk in scored_chunks[:limit]]


def answer_from_document(
    question: str, filename: str, chunks: list[DocumentChunk], ollama: OllamaService
) -> DocumentChatResponse:
    if any(chunk.table_row for chunk in chunks):
        from app.services.table_answers import table_answer
        if table := table_answer(question, [dict(filename=filename, chunks=chunks)], []):
            return table
    candidates = find_relevant_chunks(question, chunks)
    sources = [DocumentSource(filename=filename, excerpt=chunk.text, page=chunk.page, page_end=chunk.page_end,
                              context=chunk.context)
               for chunk in candidates]
    return answer_from_sources(question, sources, ollama)


def answer_from_sources(
    question: str, candidates: list[DocumentSource], ollama: OllamaService,
    *, fact_pool: list[DocumentSource] | None = None,
) -> DocumentChatResponse:
    insufficient = assess_evidence(DocumentChatResponse(answer=NO_EVIDENCE), question, "missing",
                                   "Chưa xác minh được đoạn nào trực tiếp trả lời yêu cầu.")
    if debug_enabled():
        event("evidence_shortlist", candidates=[{"chunk_id": source.chunk_id, "filename": source.filename,
                                                  "excerpt": source.excerpt} for source in candidates])
        trace_evidence("shortlist", candidates=[evidence_source(source) for source in candidates])
    if fact_pool is not None and (checked := verified_object_answer(question, candidates, fact_pool)):
        return checked
    identifiers = identifier_keys(question)
    if identifiers:
        original = candidates
        candidates = [source for source in candidates if identifiers & identifier_keys(
            f"{source.excerpt} {source.filename} {source.context}"
        )]
        if debug_enabled() and len(original) != len(candidates):
            event("evidence_rejected", reason="identifier_filter", count=len(original) - len(candidates),
                  chunks=[source.chunk_id for source in original if source not in candidates][:12])
    if not candidates:
        return insufficient
    if request := PROCESSING_REQUEST.fullmatch(" ".join(normalized_words(question))):
        return verify_processing_duration(question, request[1], candidates) or insufficient
    if conflict := conflicting_current_codes(question, candidates):
        return conflict

    groups = {}
    for source in candidates:
        groups.setdefault((source.memory_id, source.filename), []).append(source)
    multi_part = re.search(r"\b(va|and|both|compare|versus|doi chieu|so sanh|lan luot|tong hop|khac|chenh)\b",
                           " ".join(normalized_words(question)))
    if len(candidates) > EVIDENCE_BATCH_SIZE:
        batches = [candidates[i:i+EVIDENCE_BATCH_SIZE] for i in range(0,len(candidates),EVIDENCE_BATCH_SIZE)]
        verified = [result for batch in batches if (result := verify_evidence(
            question, batch, ollama, with_context=True, attempt="depth_batch"))]
        if not verified:
            return verify_direct_duration(question, candidates) or insufficient
        for result in verified:
            if result.evidence.status != "sufficient":
                return result
        sources = [s for result in verified for s in result.sources]
        conflicts = conflicting_quantities(sources,candidates) or conflicting_polarities(sources,candidates)
        if conflicts:
            return assess_evidence(DocumentChatResponse(answer="Các nguồn nêu thông tin mâu thuẫn.",
                sources=conflicts),question,"conflict","Cần kiểm tra các đoạn ở nhiều lô.")
        quotes = dict.fromkeys(line for result in verified for line in result.answer.split("\n\n"))
        return assess_evidence(DocumentChatResponse(answer="\n\n".join(quotes),sources=sources),
                               question,"supported","Đã đối chiếu các trích dẫn theo từng lô.")

    checked = verify_evidence(question, candidates, ollama, with_context=True)
    if checked is None and len(candidates) > 1:
        # Một lần thử với ít ngữ cảnh hơn nếu mô hình nhỏ bị nhiễu. Vẫn kiểm tra nguyên văn.
        uses_semantic = any(source.semantic_score for source in candidates)
        retry = candidates[:3] if uses_semantic or len(groups) == 1 else candidates
        checked = verify_evidence(question, retry, ollama, with_context=False, attempt="retry")
        if checked is None and uses_semantic:
            closest = max(candidates, key=lambda source: source.semantic_score)
            if closest.semantic_score >= RETRY_SIMILARITY:
                checked = verify_evidence(question, [closest], ollama, with_context=False, attempt="semantic_fallback")
    if len(groups) > 1 and multi_part:
        checked = add_missing_sources(question, groups, ollama, checked)
    return checked or verify_direct_duration(question, candidates) or insufficient


def verify_processing_duration(question: str, place: str, candidates: list[DocumentSource]) -> DocumentChatResponse | None:
    matches = {}
    for source in candidates:
        for sentence in DURATION_SENTENCE_BREAK.split(normalize_excerpt(source.excerpt)):
            text = " ".join(normalized_words(sentence))
            fact = PROCESSING_FACT.fullmatch(text)
            if not fact or not re.search(r"\b(?:tai|o) (?:phuong |xa |quan |huyen )?" + re.escape(place) + r"$",
                                         fact["scope"]):
                continue
            if "ngay lam viec" in fold(question) and not fact["business"]:
                continue
            matches.setdefault(fact.groups(), []).append(source.model_copy(update={"quote": sentence}))
    if not matches:
        return None
    if len(matches) > 1:
        trace_evidence("verification_decision", reason="ambiguous_processing_scope")
        message = "Bạn muốn hỏi thời gian xử lý loại hồ sơ nào?"
        return assess_evidence(DocumentChatResponse(answer=message, clarification=message), question, "missing",
                               "Chưa xác minh được một loại hồ sơ và thời hạn duy nhất trong phạm vi này.")
    sources = next(iter(matches.values()))
    trace_evidence("verified", status="accepted", method="scoped_processing_duration",
                   candidates=[evidence_source(source) for source in sources])
    return assess_evidence(DocumentChatResponse(answer=sources[0].quote, sources=sources), question, "supported",
                           "Đã xác minh thời hạn xử lý của hồ sơ trong phạm vi địa điểm được hỏi.")


def conflicting_current_codes(question: str, candidates: list[DocumentSource]) -> DocumentChatResponse | None:
    """Report competing codes for an explicit current-value request without ranking editions."""
    request = CURRENT_CODE_REQUEST.fullmatch(" ".join(normalized_words(question)))
    if not request:
        return None
    verified = []
    for source in candidates:
        for sentence in DURATION_SENTENCE_BREAK.split(normalize_excerpt(source.excerpt)):
            sentence = sentence.lstrip(" -*•")
            match = CODE_ASSERTION.fullmatch(sentence)
            if not match or " ".join(normalized_words(match["subject"])) != request[1]:
                continue
            code = match["code"].casefold()
            quote = source.model_copy(update={"quote": sentence})
            other = next((previous for value, previous in verified
                          if value != code and independent_sources(previous, quote)), None)
            if other:
                sources = [other, quote]
                trace_evidence("conflict_verification", confirmed=True, method="current_code",
                               candidates=[evidence_source(item) for item in sources])
                message = "Các nguồn nêu mã mâu thuẫn. Bạn muốn dùng tài liệu nào?"
                answer = "\n\n".join([message, *(f"{item.filename}: {item.quote}" for item in sources)])
                return assess_evidence(DocumentChatResponse(answer=answer, clarification=message, sources=sources),
                                       question, "conflict", "Hai nguồn độc lập nêu mã khác nhau cho cùng yêu cầu.")
            verified.append((code, quote))
    return None


def duration_subject(question: str) -> str | None:
    if re.search(r"[,;:\n]", question):
        return None
    request = DURATION_QUESTION.fullmatch(" ".join(normalized_words(question)))
    return request["subject"] if request and not DURATION_SCOPE_WORDS.search(request["subject"]) else None


def duration_assertion(subject: str, sentence: str) -> tuple[str, Decimal, str, str] | None:
    quantities = list(QUANTITY_IN_SENTENCE.finditer(sentence))
    if len(quantities) != 1:
        return None
    measurement = quantities[0]
    group, value = normalized_quantity(measurement)
    if group not in DURATION_GROUPS or value <= 0:
        return None
    prefix = " ".join(normalized_words(sentence[:measurement.start()]))
    predicate = DURATION_PREDICATE.fullmatch(prefix)
    if not predicate or predicate["subject"] != subject:
        return None
    suffix = sentence[measurement.end():].strip().rstrip(".").strip()
    basis = " ".join(normalized_words(suffix))
    if suffix and (not DURATION_BASIS.fullmatch(basis) or DURATION_SCOPE_WORDS.search(basis)):
        return None
    bound = {None: "exact", "toi da": "maximum", "nhieu nhat": "maximum",
             "toi thieu": "minimum", "it nhat": "minimum"}[predicate["bound"]]
    return group, value, bound, re.sub(r"^(?:cho|tren) ", "", basis)


def verify_direct_duration(question: str, candidates: list[DocumentSource]) -> DocumentChatResponse | None:
    """Verify a complete duration assertion with the exact normalized subject and predicate."""
    subject = duration_subject(question)
    if subject is None:
        return None

    matches = {}
    for source in candidates:
        excerpt = normalize_excerpt(source.excerpt)
        for sentence in DURATION_SENTENCE_BREAK.split(excerpt):
            if (key := duration_assertion(subject, sentence)) and explicit_evidence_scope(question, source, sentence):
                matches.setdefault(key, []).append(source.model_copy(update={"quote": sentence}))

    if not matches:
        return None
    diagnostics = debug_enabled()
    if diagnostics:
        trace_evidence("verification", start="verification", question=question, attempt="direct_duration",
                       with_context=False, partial=False, config={"exact_subject": True, "single_duration": True},
                       candidates=[dict(evidence_source(source), source_index=index)
                                   for index, source in enumerate(candidates, 1)])
    if len(matches) != 1:
        if diagnostics:
            trace_evidence("verification_decision", reason="ambiguous_duration_assertions")
            trace_evidence("verified", status="failed", method="direct_duration", candidates=[])
        return None
    sources = sorted(next(iter(matches.values())),
                     key=lambda source: (source.filename.casefold(), source.filename, source.chunk_id or 0))
    citations = list({(source.document_id, source.memory_id, source.filename, source.chunk_id): source
                      for source in sources}.values())
    if diagnostics:
        trace_evidence("verified", status="accepted", method="direct_duration", candidates=[
            dict(evidence_source(source), reason="backend_accepted") for source in citations
        ])
    return assess_evidence(DocumentChatResponse(answer=sources[0].quote, sources=citations), question, "supported",
                           "Đã đối chiếu nguyên văn đối tượng, thời lượng, giới hạn và phạm vi áp dụng.")


def assess_evidence(reply: DocumentChatResponse, requirement: str, status: str, reason: str) -> DocumentChatResponse:
    reply.evidence = EvidenceAssessment.from_findings([
        EvidenceFinding(requirement=requirement, status=status, reason=reason),
    ])
    return reply


def add_missing_sources(question: str, groups: dict, ollama: OllamaService,
                        initial: DocumentChatResponse | None = None) -> DocumentChatResponse | None:
    # Khi Qwen mới trích một phần, xét riêng từng nguồn còn lại và chỉ ghép câu đã kiểm chứng.
    replies = [initial] if initial else []
    covered = {(source.memory_id, source.filename) for source in initial.sources} if initial else set()
    for key, group in groups.items():
        if key in covered:
            continue
        checked = verify_evidence(question, group, ollama, with_context=True, partial=True, attempt="source_group")
        if checked:
            replies.append(checked)
    if not replies:
        return None
    if conflict := next((reply for reply in replies if reply.evidence.findings[0].status == "conflict"), None):
        return conflict
    if unresolved := next((reply for reply in replies if reply.answer.startswith("Chưa đủ căn cứ xác minh nguồn mâu thuẫn")), None):
        return unresolved
    sources = [source for reply in replies for source in reply.sources]
    if len({(source.memory_id, source.filename) for source in sources}) == 1:
        return replies[0]

    lines = {}
    for reply in replies:
        for quote in reply.answer.split("\n\n"):
            source = next((source for source in reply.sources if quote in normalize_excerpt(source.excerpt)), None)
            if source is None:
                continue
            lines.setdefault(quote, []).append(source)
    answer_lines = []
    for quote, supporting_sources in lines.items():
        representative = min(supporting_sources, key=lambda source: (source.filename.casefold(), source.filename))
        answer_lines.append(f"{representative.filename}:\n{quote}")
        if debug_enabled() and len(supporting_sources) > 1:
            trace_evidence("duplicate_fact", reason="verbatim_quote_stable_filename_order",
                           candidates=[dict(evidence_source(source), quote=quote,
                                            reason="representative_evidence" if source is representative else "duplicate_fact")
                                       for source in supporting_sources])
    answer = "\n\n".join(answer_lines)
    status = "supported" if initial and initial.evidence.status == "sufficient" else "partial"
    reason = ("Các trích dẫn đã đối chiếu trực tiếp với đoạn nguồn." if status == "supported" else
              "Đã xác minh các đoạn được trích riêng theo nguồn. Chưa xác nhận đủ toàn bộ yêu cầu.")
    return assess_evidence(DocumentChatResponse(answer=answer, sources=sources), question, status, reason)


def normalize_excerpt(text: str) -> str:
    return unicodedata.normalize("NFC", " ".join(text.split()))


def conflicting_quantities(sources: list[DocumentSource], candidates: list[DocumentSource]) -> list[DocumentSource]:
    # The complete sentence and its section must agree except for one measured value.
    # A different year, condition, unit or negation therefore produces a different signature.
    def fact(sentence: str, source: DocumentSource) -> tuple[tuple, Decimal] | None:
        matches = list(QUANTITY_IN_SENTENCE.finditer(sentence))
        if len(matches) != 1:
            return None
        value = matches[0]
        group, quantity = normalized_quantity(value)
        suffix = sentence[value.end():].lstrip()
        unit = group
        pattern = (*normalized_words(sentence[:value.start()]), unit, *normalized_words(suffix))
        section = source.context.removeprefix(source.filename).strip()
        periods = edition_markers(source)
        return (tuple(normalized_words(section)), periods, pattern), quantity

    pool = {}
    for source in candidates:
        for sentence in SENTENCE_BREAK.split(normalize_excerpt(source.excerpt)):
            if parsed := fact(sentence, source):
                signature, value = parsed
                pool.setdefault(signature, []).append((value, source, sentence))
    for source in sources:
        complete = SENTENCE_BREAK.split(normalize_excerpt(source.excerpt))
        for quote in (source.quote or source.excerpt).split("\n\n"):
            if normalize_excerpt(quote) not in complete:
                continue
            if parsed := fact(quote, source):
                signature, value = parsed
                other = next(((candidate, sentence) for amount, candidate, sentence in pool.get(signature, [])
                              if amount != value and
                              independent_sources(candidate, source)), None)
                if other:
                    candidate, sentence = other
                    return [source, candidate.model_copy(update={"quote": sentence})]
    return []


def edition_markers(source: DocumentSource) -> tuple[str, ...]:
    text = " ".join(normalized_words(f"{source.filename} {source.context}"))
    return tuple(sorted(set(re.findall(r"\b(?:20\d{2}|v\d+|(?:rev|ban|version|phien ban) \d+)\b", text))))


def conflicting_polarities(sources: list[DocumentSource]) -> list[DocumentSource]:
    # Compare complete symmetric statements in the same subsection and edition.
    negation = re.compile(r"\b(?:không|not)\s+", re.I)
    seen = {}
    for source in sources:
        section = tuple(normalized_words(source.context.removeprefix(source.filename)))
        periods = edition_markers(source)
        if not section:
            continue
        for quote in (source.quote or "").split("\n\n"):
            if quote not in SENTENCE_BREAK.split(normalize_excerpt(source.excerpt)):
                continue
            normalized, count = negation.subn("", quote)
            if count > 1:
                continue
            signature = (section, periods, tuple(normalized_words(normalized)))
            previous = seen.get(signature)
            if previous and previous[0] != bool(count) and independent_sources(previous[1], source):
                return [previous[1], source]
            seen[signature] = (bool(count), source)
    return []


def verify_evidence(question: str, candidates: list[DocumentSource], ollama: OllamaService,
                    *, with_context: bool, partial: bool = False,
                    attempt: str = "initial") -> DocumentChatResponse | None:
    observing = debug_enabled()
    if observing:
        trace_evidence("verification", start="verification", question=question, attempt=attempt,
                       with_context=with_context, partial=partial, config={
                           "semantic_quote_support": QUOTE_SUPPORT_SIMILARITY, "semantic_retry": RETRY_SIMILARITY,
                           "minimum_terms_for_coverage": MIN_COVERAGE_TERMS,
                           "minimum_focused_terms": MIN_FOCUSED_TERMS,
                           "coverage_fraction": 1 / COVERAGE_DENOMINATOR,
                       }, candidates=[
                           dict(evidence_source(source), source_index=index)
                           for index, source in enumerate(candidates, 1)
                       ])
    result = verify_proposals(question, candidates, ollama, with_context=with_context, partial=partial)
    if observing:
        trace_evidence("verified", status="accepted" if result else "failed", candidates=[
            dict(evidence_source(source), reason="backend_accepted") for source in result.sources
        ] if result else [], findings=[finding.model_dump() for finding in result.evidence.findings] if result else [])
    return result


def verify_proposals(question: str, candidates: list[DocumentSource], ollama: OllamaService,
                     *, with_context: bool, partial: bool) -> DocumentChatResponse | None:
    try:
        reply = ollama.select_evidence(
            question, [source.excerpt for source in candidates],
            contexts=[source.context for source in candidates] if with_context else None,
            partial=partial,
        )
        evidence = EvidenceReply.model_validate_json(reply)
    except ValidationError:
        event("evidence_rejected", reason="invalid_structured_output")
        return None

    if debug_enabled():
        proposed = {item.source for item in evidence.quotes}
        trace_evidence("qwen_proposal", conflict=evidence.conflict, candidates=[
            {"source_index": item.source, "quote": item.quote,
             "chunk_id": candidates[item.source - 1].chunk_id if 1 <= item.source <= len(candidates) else None}
            for item in evidence.quotes
        ], unproposed=[{"source_index": index, "chunk_id": source.chunk_id, "reason": "qwen_not_proposed"}
                       for index, source in enumerate(candidates, 1) if index not in proposed])

    quotes = []
    sources = {}
    expected = identifier_keys(question)
    named_attributes = requested_fact_attributes(question)
    duration = duration_subject(question)
    requested = attributes_for(question) if len(expected) == 1 else set()
    if len(requested) != 1 and not OVERVIEW.search(fold(question)):
        requested = set()
    for item in evidence.quotes:
        if not 1 <= item.source <= len(candidates):
            event("evidence_rejected", reason="candidate_index_out_of_range", position=item.source)
            continue
        source = candidates[item.source - 1]
        quote = normalize_excerpt(item.quote)
        # Chỉ hiển thị câu trích xác minh được trong đúng đoạn nguồn mà mô hình chọn.
        excerpt = normalize_excerpt(source.excerpt)
        if not quote or quote not in excerpt:
            event("evidence_rejected", reason="quote_not_in_excerpt", chunk_id=source.chunk_id, position=item.source)
            continue
        if not is_summary_request(question) and not explicit_evidence_scope(question, source, quote):
            event("evidence_rejected", reason="explicit_time_scope", chunk_id=source.chunk_id, position=item.source)
            continue
        supported_quotes = []
        for part in clauses(quote) if expected or duration or named_attributes else [quote]:
            mentioned = identifier_keys(part)
            heading = identifier_keys(source.context.removeprefix(source.filename))
            if duration and (part not in DURATION_SENTENCE_BREAK.split(excerpt) or not duration_assertion(duration, part)):
                event("evidence_rejected", reason="duration_scope_mismatch", chunk_id=source.chunk_id, position=item.source)
            elif expected and (not (mentioned or heading) & expected or mentioned - expected):
                event("evidence_rejected", reason="entity_mismatch", chunk_id=source.chunk_id, position=item.source)
            elif requested and attributes_for(part) != requested:
                event("evidence_rejected", reason="attribute_mismatch", chunk_id=source.chunk_id, position=item.source)
            elif named_attributes and not named_attributes <= requested_fact_attributes(part):
                event("evidence_rejected", reason="requested_attribute_missing", chunk_id=source.chunk_id,
                      position=item.source)
            else:
                supported_quotes.append(part)
        for part in supported_quotes:
            if part not in quotes:
                quotes.append(part)
            previous = sources.get(item.source)
            cited_text = previous.quote if previous else part
            if previous and part not in previous.quote.split("\n\n"):
                cited_text += f"\n\n{part}"
            sources[item.source] = source.model_copy(update={"quote": cited_text})

    if not quotes:
        event("evidence_rejected", reason="no_verified_quotes")
        return None
    if not partial and not is_summary_request(question):
        # Một câu trích đúng nguyên văn vẫn có thể nói về thuộc tính khác của cùng đối tượng.
        question_terms = search_terms(question)
        verified_terms = search_terms(" ".join([*quotes, *(source.context for source in sources.values())]))
        verified_matches = len(question_terms & verified_terms)
        semantic_support = any(source.semantic_score >= QUOTE_SUPPORT_SIMILARITY for source in sources.values())
        coverage_failed = (len(question_terms) >= MIN_COVERAGE_TERMS
                           and COVERAGE_DENOMINATOR * verified_matches < len(question_terms)
                           and not semantic_support)
        if len(question_terms) >= MIN_COVERAGE_TERMS:
            trace_evidence("verification_check", check="quote_term_coverage", passed=not coverage_failed,
                           matched=verified_matches, total=len(question_terms), semantic_support=semantic_support)
        if coverage_failed:
            event("evidence_rejected", reason="quote_term_coverage", matched=verified_matches, total=len(question_terms))
            return None
        # Named anchors found in supplied excerpts must be present in the selected evidence.
        from app.services.conversation_context import named_spans
        # Alphanumeric identifiers have their own guard. A name span can end before its digits.
        names = [set(normalized_words(question[begin:end])) for begin, end in named_spans(question)
                 if (end == len(question) or not question[end].isdigit())
                 and (begin == 0 or not question[begin-1].isdigit())]
        if len(names) == 1:
            explicit = any(names[0] <= set(normalized_words(c.excerpt)) for c in candidates)
            entity_supported = any(names[0] <= set(normalized_words(
                source.excerpt if explicit else f"{source.excerpt} {source.context}"
            )) for source in sources.values())
            trace_evidence("verification_check", check="named_entity", passed=entity_supported)
            if not entity_supported:
                event("evidence_rejected", reason="different_named_entity")
                return None
    answer = "\n\n".join(quotes)
    selected = list(sources.values())
    conflicts = conflicting_quantities(selected, candidates) or conflicting_polarities(selected)
    if debug_enabled():
        trace_evidence("conflict_verification", confirmed=bool(conflicts), proposed=evidence.conflict,
                       candidates=[evidence_source(source) for source in conflicts])
    if conflicts:
        excerpts = "\n\n".join(f"{source.filename}\n{source.quote}" for source in conflicts)
        reply = DocumentChatResponse(answer="Các nguồn nêu thông tin mâu thuẫn. Cần làm rõ điều kiện hoặc phiên bản.\n\n"
                                          + excerpts, sources=conflicts)
        return assess_evidence(reply, question, "conflict",
                               "Có nhiều trích dẫn nguyên văn được nhận diện là mâu thuẫn trong cùng phạm vi.")
    if evidence.conflict:
        reply = DocumentChatResponse(answer="Chưa đủ căn cứ xác minh nguồn mâu thuẫn trong cùng phạm vi.",
                                     sources=selected)
        return assess_evidence(reply, question, "partial",
                               "Các đoạn đã đối chiếu nguyên văn. Chưa xác định được chúng cùng đối tượng, tiêu chí và điều kiện.")
    if not partial and not is_summary_request(question):
        conditional = re.search(r"\b(?:neu|chi khi|ngoai tru|dong thoi|truong hop|provided that|unless)\b",
                                " ".join(normalized_words(question)))
        topic_terms = search_terms(" ".join(source.context for source in selected))
        focused = question_terms - topic_terms
        quote_terms = search_terms(" ".join(quotes))
        weak_quote = (NARROW_ATTRIBUTES.search(" ".join(normalized_words(question)))
                      and len(focused) >= MIN_FOCUSED_TERMS
                      and COVERAGE_DENOMINATOR * len(focused & quote_terms) < len(focused))
        if conditional or weak_quote:
            try:
                supported = ollama.quotes_support(question, [
                    {"quote": source.quote, "context": source.context} for source in selected
                ])
            except OllamaError:
                supported = False
            trace_evidence("verification_check", check="conditional" if conditional else "attribute", passed=supported)
            if not supported:
                event("evidence_rejected", reason="conditional_quote_verification" if conditional else "focused_quote_verification")
                return None
    if partial:
        reason = "Đã kiểm tra nguyên văn trích dẫn. Phạm vi kiểm chứng giới hạn trong nhóm nguồn này."
    else:
        reason = "Trích dẫn trả lời trực tiếp yêu cầu và khớp nguyên văn với đoạn nguồn đã kiểm tra."
    reply = DocumentChatResponse(answer=answer, sources=list(sources.values()))
    return assess_evidence(reply, question, "partial" if partial else "supported", reason)
