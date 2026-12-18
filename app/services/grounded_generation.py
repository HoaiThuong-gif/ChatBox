"""Rewrite verified extracts only. Never persist an unvalidated draft as evidence."""
import re
import sqlite3
import unicodedata

from app.repositories.memory_repository import CHUNK_TEXT
from app.repositories.semantic_cache_repository import sources_live
from app.services.developer_debug import event
from app.services.document_service import EVIDENCE_BATCH_SIZE, normalize_excerpt
from app.services.ollama_service import OllamaError
from app.services.turn_intent import lines, location, missing, sections

MEASURE = re.compile(
    r"(?<!\w)([+-]?\d+(?:[.,:/-]\d+)*)(?:\s*(%|‰|₫|đồng|vnđ|vnd|usd|eur|"
    r"(?:triệu|tỷ|nghìn|ngàn)(?:\s+(?:đồng|vnđ|vnd|usd|eur))?|"
    r"tín chỉ|điểm|ngày|tháng|năm|tuần|giờ|phút|giây|kg|km|cm|mm|m²|m|gb|mb|người|máy)(?!\w))?")
OPERATORS = (
    (r"\btừ\s+(\d+(?:[.,]\d+)?(?:\s+\w+)?)\s+trở lên\b",r"≥ \1"),
    (r"\btừ\s+(\d+(?:[.,]\d+)?(?:\s+\w+)?)\s+trở xuống\b",r"≤ \1"),
    (r">=|\b(?:ít nhất|tối thiểu|không dưới|không nhỏ hơn|lớn hơn hoặc bằng)\b","≥"),
    (r"<=|\b(?:tối đa|nhiều nhất|không quá|không vượt quá|nhỏ hơn hoặc bằng)\b","≤"),
    (r"\b(?:dưới|nhỏ hơn|thấp hơn)\b","<"),
    (r"\b(?:trên|lớn hơn|cao hơn)\b",">"),
)
MODALITY = re.compile(r"\b(bắt buộc(?: phải)?|phải|cần|có thể|được phép|không|chưa|cấm|chỉ khi|"
                      r"trừ khi|ngoại trừ|ngoại lệ|trừ|nếu|trước|sau|trở lên|trở xuống)\b")
CAUSE = re.compile(r"\b(?:bởi|vì|do|để|nhằm|nên|nguyên nhân|lý do|dẫn đến|vì thế|do đó|khiến|vì vậy)\b")
CODE = re.compile(r"\b[a-z]+[a-z0-9-]*\d[a-z0-9-]*\b")
ENTITY = re.compile(r"\b(?:[A-ZĐ]{2,}|[A-ZĐ][a-zà-ỹ]+(?:\s+[A-ZĐ][a-zà-ỹ]+)+)\b")
OP = re.compile(r"[≥≤<>]")
TIME_SCOPE = re.compile(r"\b(?:trong|vào|trước|sau|từ|đến|kể từ)\s+(?:học kỳ|kỳ|năm học|tháng|ngày|tuần|quý|năm)\b")


def normalized(text):
    text = unicodedata.normalize("NFC"," ".join(text.casefold().split()))
    text = re.sub(r"^điều kiện ([^:,]+?)(?::| là )",r"để \1, ",text)
    text = re.sub(r"\bcông nghệ thông tin\b","cntt",text)
    for pattern, replacement in OPERATORS:
        text = re.sub(pattern,replacement,text)
    return text


def quantities(text):
    """Bind the operator and nearest subject words to each value, preserving order."""
    previous = 0
    for match in MEASURE.finditer(text):
        before = text[previous:match.start()]
        unit = match[2] or ""
        unit = re.sub(r"(?:vnđ|vnd|₫)$","đồng",unit)
        words = [word for word in re.findall(r"\w+",before) if word not in
                 {"là","của","ngành","và","với","ở","mức","chi","phí","học","đồng","được","phải","đạt","từ"}]
        yield (match[1],unit,tuple(OP.findall(before))), words[-3:]
        previous = match.end()


def check_pair(quote, claim):
    """A hard mismatch cannot be overridden by an LLM verdict."""
    a,b = normalized(quote), normalized(claim)
    if not b or re.search(r"\[\d+\]|https?://",b) or len(b)>max(160,2*len(a)):
        return "invalid_claim"
    if CODE.findall(a) != CODE.findall(b):
        return "identifier_changed"
    if OP.findall(a) != OP.findall(b):
        return "operator_changed"
    if MODALITY.findall(a) != MODALITY.findall(b):
        return "modality_or_negation_changed"
    if TIME_SCOPE.findall(a) != TIME_SCOPE.findall(b):
        return "time_scope_changed"
    if CAUSE.findall(a) != CAUSE.findall(b):
        return "causal_link_changed"
    old, new = list(quantities(a)), list(quantities(b))
    if [v for v,_ in old] != [v for v,_ in new]:
        return "value_or_unit_changed"
    for (_,left),(_,right) in zip(old,new):
        if left and (not right or left[-1] != right[-1]):
            return "subject_value_mismatch"
    if any(normalized(name) not in a for name in ENTITY.findall(claim)):
        return "new_entity"
    return None


def bind_sources(repo, reply):
    """Resolve attachment-only excerpts to their indexed chunk, then check the live revision."""
    with repo.connect() as db:
        for source in reply.sources:
            if source.chunk_id is None and source.document_id is not None:
                row = db.execute(f"""SELECT c.id,c.memory_id FROM memory_chunks c
                    JOIN memory_items i ON i.id=c.memory_id JOIN document_texts d ON d.processing_key=i.processing_key
                    WHERE i.processing_key=? AND {CHUNK_TEXT}=? AND c.page IS ? ORDER BY c.id LIMIT 1""",
                    (source.processing_key,source.excerpt,source.page)).fetchone()
                if row:
                    source.chunk_id, source.memory_id = row
        return sources_live(db,reply,require_chunks=True)


def generate(repo, ollama, question, reply, depth, *, bullets=False):
    """One generated item per evidence unit. Keep source IDs outside the model."""
    quotes = lines(reply)
    if reply.answer_origin != "memory" or not reply.evidence or reply.evidence.status != "sufficient":
        return reply
    if not quotes:
        event("grounded_generation",status="skipped",reason="no_rewritable_quote",depth=depth)
        return reply

    def report(status, reason, **extra):
        event("grounded_generation",status=status,reason=reason,depth=depth,**extra)

    # A stale source cannot serve even as a verbatim fallback.
    try:
        if not bind_sources(repo,reply):
            report("rejected","source_unavailable")
            return missing("Nguồn hoặc phiên bản đã thay đổi. Hãy kiểm tra tài liệu và hỏi lại.")
    except sqlite3.DatabaseError:
        report("rejected","source_check_failed")
        return missing("Chưa kiểm tra được nguồn tài liệu. Hãy thử lại.")
    if any(not s.quote or any(normalize_excerpt(q) not in normalize_excerpt(s.excerpt)
                              for q in s.quote.split("\n\n")) for s in reply.sources):
        report("rejected","quote_mismatch")
        return missing("Chưa xác minh được trích dẫn với đoạn gốc.")

    def fallback(reason):
        report("fallback",reason)
        if depth=="detailed":
            reply.answer = "\n".join(f"{n}. {part}" for n,part in enumerate(sections(quotes),1))
            reply.answer += "\n\n"+location(reply)
        elif depth=="short":
            reply.answer = " ".join(units)
        else:
            reply.answer = "\n\n".join(quotes)
        return reply

    units = sections(quotes) if depth=="detailed" else quotes
    if depth == "short":
        # Strip only a heading repeated verbatim in the question, never a qualifying scope.
        units = [body.strip() if sep and body.strip() and title.casefold() in question.casefold() and
                 title.casefold().startswith("điều kiện ") else q
                 for q in units for title,sep,body in [q.partition(":")]]
    attributed = [(q, next(i for i,s in enumerate(reply.sources,1)
                          if normalize_excerpt(q) in normalize_excerpt(s.quote))) for q in units]
    output = []
    reviews = 0
    for start in range(0,len(attributed),EVIDENCE_BATCH_SIZE):
        group = attributed[start:start+EVIDENCE_BATCH_SIZE]
        facts = [q for q,_ in group]
        try:
            draft = ollama.rewrite_evidence(question,facts,depth)
            if not isinstance(draft,list) or len(draft)!=len(facts) or not all(isinstance(c,str) for c in draft):
                return fallback("invalid_structure")
            pairs = []
            for (quote, index), claim in zip(group,draft):
                claim = normalize_excerpt(claim)
                if reason := check_pair(quote,claim):
                    return fallback(reason)
                if claim.rstrip(".") != quote.rstrip("."):
                    pairs.append({"quote":quote,"claim":claim})
                output.append((claim,index))
            if pairs:
                reviews += 1
                if ollama.quotes_support(question,pairs) is not True:
                    return fallback("semantic_verification_failed")
        except (OllamaError,ValueError,KeyError,TypeError):
            return fallback("model_error")
    if depth=="detailed":
        reply.answer = "\n".join(f"{i}. {text} [{ref}]" for i,(text,ref) in enumerate(output,1))
        reply.answer += "\n\n" + location(reply)
        if len(output)==1:
            reply.answer += "\nChưa xác minh được chi tiết bổ sung cho câu hỏi này."
    elif depth=="short" and not bullets:
        reply.answer = " ".join(text for text,_ in output)
    else:
        reply.answer = "\n".join(("• " if bullets else "")+f"{text} [{ref}]" for text,ref in output)
    report("accepted","verified",units=len(units),semantic_reviews=reviews)
    return reply
