"""Ranked document excerpts and adjacent evidence from the same section."""
import json
import re

from app.models.chat import DocumentSource
from app.repositories.memory_repository import ACTIVE_SOURCE, CHUNK_TEXT, CHUNK_PAGE_END
from app.services.developer_debug import event
from app.services.document_service import search_terms, normalize_excerpt
from app.services.rules import STYLES

LIMITS = {"short": 5, "normal": 8, "detailed": 15}


def resolve_depth(request, selected, override, rule):
    if request.action == "expand":
        return "detailed"
    if request.action == "summary":
        return "short"
    if selected and not override:
        return selected
    style = override or rule
    return next((d for d in ("short", "detailed") if STYLES[d] == style), "normal")


def neighbours(repo, anchors, attachments):
    ids = [s.chunk_id for s in anchors if s.chunk_id is not None]
    if ids and repo:
        with repo.connect() as db:
            rows = db.execute(f"""SELECT c.id,c.memory_id,i.processing_key,i.source,c.page,c.context,
                {CHUNK_TEXT} AS text,{CHUNK_PAGE_END} AS page_end
                FROM memory_chunks a JOIN memory_chunks c ON c.memory_id=a.memory_id
                AND c.chunk_position IN (a.chunk_position-1,a.chunk_position+1)
                AND c.context=a.context AND trim(a.context)<>''
                JOIN memory_items i ON c.memory_id=i.id JOIN document_texts d ON i.processing_key=d.processing_key
                WHERE a.id IN (SELECT value FROM json_each(?)) AND i.review_reason IS NULL
                AND d.review_reason IS NULL AND {ACTIVE_SOURCE}
                ORDER BY a.id,c.chunk_position""", (json.dumps(ids),)).fetchall()
        for row in rows:
            yield DocumentSource(filename=row["source"],memory_id=row["memory_id"],chunk_id=row["id"],
                                 processing_key=row["processing_key"],context=row["context"],page=row["page"],
                                 page_end=row["page_end"],excerpt=row["text"])
    for doc in attachments:
        wanted = {(s.excerpt,s.page) for s in anchors if s.document_id == doc["document_id"]}
        if not wanted:
            continue
        chunks = doc["chunks"]
        for index, chunk in enumerate(chunks):
            if not chunk.context.strip() or (chunk.text,chunk.page) not in wanted:
                continue
            for pos in (index-1,index+1):
                if 0 <= pos < len(chunks) and chunks[pos].context == chunk.context:
                    other = chunks[pos]
                    yield DocumentSource(filename=doc["filename"],document_id=doc["document_id"],
                        document_revision=doc["revision"],processing_key=doc["processing_key"],
                        context=other.context,page=other.page,page_end=other.page_end,excerpt=other.text)


def select_depth(repo, question, ranked, attachments, depth):
    limit = LIMITS[depth]
    seen, selected = set(), []
    terms = search_terms(question)

    def keep(source):
        text = normalize_excerpt(source.excerpt)
        key = (source.processing_key or source.filename, text)
        if not text or key in seen or len(selected) >= limit:
            return
        seen.add(key)
        selected.append(source)

    if depth == "detailed":
        for source in ranked:
            if (terms & search_terms(source.excerpt+" "+source.context) or source.semantic_score >= 0.48):
                keep(source)
        direct = selected[:]
        selected.clear()
        seen.clear()
        for source in direct[:8]:
            keep(source)
        before = len(selected)
        for source in neighbours(repo, selected[:], attachments):
            if terms & search_terms(source.excerpt) or re.search(
                    r"\b(?:trừ|ngoại lệ|trường hợp|điều kiện|chỉ khi|tuy nhiên|không áp dụng|except|unless)\b",
                    source.excerpt, re.I):
                keep(source)
        adjacent = len(selected)-before
        for source in direct[8:]:
            keep(source)
    else:
        adjacent = 0
        for source in ranked:
            keep(source)
    event("answer_depth", depth=depth, limit=limit, selected=len(selected), adjacent=adjacent)
    return selected
