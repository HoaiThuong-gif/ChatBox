import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from pathlib import PurePosixPath
from textwrap import wrap

from pydantic import ValidationError

from app.models.chat import DocumentChatResponse, DocumentSource, EvidenceReply
from app.services.ollama_service import OllamaService
from app.services.pdf_reader import read_pdf
from app.services.word_reader import read_docx, read_legacy_doc

MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_TEXT_CHARS = 250_000
MAX_PDF_PAGES = 60
CHUNK_CHARS = 650
MAX_CANDIDATES = 5
EVIDENCE_BATCH_SIZE = 8
DOCUMENT_EXTENSIONS = {".md", ".pdf", ".doc", ".docx"}
# Tăng phiên bản khi cách đọc hoặc cách chia đoạn thay đổi.
EXTRACTION_VERSION = "extraction-4"
PDF_EXTRACTION_VERSION = "extraction-5"
RETRIEVAL_VERSION = "keyword-12"
NO_EVIDENCE = "Không đủ thông tin trong tài liệu để trả lời câu hỏi này."
STOP_WORDS = set(
    "ai ay bao bi bo cac cai can cho co cua da dang dau day den duoc gi hay hon khac khi "
    "khong la lai lam luc moi mot nao nay nhieu nhung noi o phai ra roi sao se theo thi "
    "toi tren trong tu va ve vi voi vui long biet the nao nhu hay giup minh em ban "
    "what when where which how who is are the in at for to does do can me please".split()
)


@dataclass(frozen=True)
class DocumentChunk:
    text: str
    page: int | None = None
    context: str = ""


@dataclass(frozen=True)
class ProcessedDocument:
    text: str
    chunks: list[DocumentChunk]
    pages: list[str] | None = None
    report: list[dict] | None = None


def read_document(filename: str, content: bytes) -> list[DocumentChunk]:
    return process_document(filename, content).chunks


def extraction_version(extension: str) -> str:
    return PDF_EXTRACTION_VERSION if extension == ".pdf" else EXTRACTION_VERSION


def process_document(filename: str, content: bytes) -> ProcessedDocument:
    extension = PurePosixPath(filename).suffix.lower()
    pages, report = None, None
    if extension == ".pdf":
        pages, report = read_pdf(content, MAX_PDF_PAGES, MAX_TEXT_CHARS)
        text = "\n\n".join(pages)
        # Chia từng trang riêng để trích dẫn hiển thị đúng số trang của đoạn nguồn.
        chunks = [chunk for number, page in enumerate(pages, start=1) for chunk in split_pdf_page(page, number)]
    else:
        readers = {".md": read_markdown, ".doc": read_legacy_doc, ".docx": read_docx}
        reader = readers.get(extension)
        if reader is None:
            raise ValueError("Vui lòng chọn file .md, .pdf, .doc hoặc .docx.")
        text = reader(content)
        if len(text) > MAX_TEXT_CHARS:
            raise ValueError("Tài liệu vượt quá 250.000 ký tự.")
        chunks = split_text(text)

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


def split_pdf_page(text: str, page: int) -> list[DocumentChunk]:
    # Tiêu đề được giữ làm ngữ cảnh của đoạn, nhưng đoạn trích vẫn thuộc riêng trang này.
    chunks = []
    section = ""
    lines = []
    for line in text.splitlines():
        line = line.strip()
        heading = re.match(r"^(?:[IVX]+[.]|\d+(?:\.\d+)*[.]?)\s+\D", line)
        if heading and len(line) < 105:
            chunks.extend(DocumentChunk(chunk.text, page, section) for chunk in split_text("\n".join(lines), page))
            section, lines = line, [line]
        elif re.match(r"^[-+*•–—]\s+", line):
            # Các dòng điều kiện thường có nhiều mức điểm khác nhau. Giữ từng gạch đầu dòng riêng.
            chunks.extend(DocumentChunk(chunk.text, page, section) for chunk in split_text("\n".join(lines), page))
            lines = [line]
        else:
            lines.append(line)
    chunks.extend(DocumentChunk(chunk.text, page, section) for chunk in split_text("\n".join(lines), page))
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
    candidates = find_relevant_chunks(question, chunks)
    sources = [DocumentSource(filename=filename, excerpt=chunk.text, page=chunk.page, context=chunk.context)
               for chunk in candidates]
    return answer_from_sources(question, sources, ollama)


def answer_from_sources(
    question: str, candidates: list[DocumentSource], ollama: OllamaService
) -> DocumentChatResponse:
    insufficient = DocumentChatResponse(answer=NO_EVIDENCE)
    if not candidates:
        return insufficient

    groups = {}
    for source in candidates:
        groups.setdefault((source.memory_id, source.filename), []).append(source)
    multi_part = re.search(r"\b(va|and|both|compare|versus|doi chieu|so sanh|lan luot|tong hop|khac|chenh)\b",
                           " ".join(normalized_words(question)))
    if len(candidates) > EVIDENCE_BATCH_SIZE:
        return add_missing_sources(question, groups, ollama) or insufficient

    checked = verify_evidence(question, candidates, ollama, with_context=True)
    if checked is None and len(candidates) > 1:
        # Một lần thử với ít ngữ cảnh hơn nếu mô hình nhỏ bị nhiễu. Vẫn kiểm tra nguyên văn.
        retry = candidates if len(groups) > 1 else candidates[:3]
        checked = verify_evidence(question, retry, ollama, with_context=False)
    if len(groups) > 1 and multi_part:
        checked = add_missing_sources(question, groups, ollama, checked)
    return checked or insufficient


def add_missing_sources(question: str, groups: dict, ollama: OllamaService,
                        initial: DocumentChatResponse | None = None) -> DocumentChatResponse | None:
    # Khi Qwen mới trích một phần, xét riêng từng nguồn còn lại và chỉ ghép câu đã kiểm chứng.
    replies = [initial] if initial else []
    covered = {(source.memory_id, source.filename) for source in initial.sources} if initial else set()
    for key, group in groups.items():
        if key in covered:
            continue
        checked = verify_evidence(question, group, ollama, with_context=True, partial=True)
        if checked:
            replies.append(checked)
    if not replies:
        return None
    sources = [source for reply in replies for source in reply.sources]
    if len({(source.memory_id, source.filename) for source in sources}) == 1:
        return replies[0]

    lines = {}
    for reply in replies:
        for quote in reply.answer.split("\n\n"):
            source = next(source for source in reply.sources if quote in normalize_excerpt(source.excerpt))
            lines[(source.filename, quote)] = None
    answer = "\n\n".join(f"{filename}:\n{quote}" for filename, quote in lines)
    return DocumentChatResponse(answer=answer, sources=sources)


def normalize_excerpt(text: str) -> str:
    return unicodedata.normalize("NFC", " ".join(text.split()))


def verify_evidence(question: str, candidates: list[DocumentSource], ollama: OllamaService,
                    *, with_context: bool, partial: bool = False) -> DocumentChatResponse | None:
    try:
        reply = ollama.select_evidence(
            question, [source.excerpt for source in candidates],
            contexts=[source.context for source in candidates] if with_context else None,
            partial=partial,
        )
        evidence = EvidenceReply.model_validate_json(reply)
    except ValidationError:
        return None

    quotes = []
    sources = {}
    for item in evidence.quotes:
        if not 1 <= item.source <= len(candidates):
            continue
        source = candidates[item.source - 1]
        quote = normalize_excerpt(item.quote)
        # Chỉ hiển thị câu trích xác minh được trong đúng đoạn nguồn mà mô hình chọn.
        excerpt = normalize_excerpt(source.excerpt)
        if not quote or quote not in excerpt:
            continue
        if quote not in quotes:
            quotes.append(quote)
        sources[item.source] = source

    if not quotes:
        return None
    if not partial and not is_summary_request(question):
        # Một câu trích đúng nguyên văn vẫn có thể nói về thuộc tính khác của cùng đối tượng.
        question_terms = search_terms(question)
        verified_terms = search_terms(" ".join([*quotes, *(source.context for source in sources.values())]))
        if len(question_terms) >= 4 and 2 * len(question_terms & verified_terms) < len(question_terms):
            return None
    return DocumentChatResponse(answer="\n\n".join(quotes), sources=list(sources.values()))
