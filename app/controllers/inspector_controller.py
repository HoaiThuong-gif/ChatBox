import json
from time import time
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import ValidationError

from app.controllers.chat_controller import Workspace, local_configuration
from app.models.chat import DocumentChatResponse
from app.repositories.chroma_repository import VectorStoreError
from app.repositories.memory_repository import ACTIVE_SOURCE, CHUNK_JSON, CHUNK_PAGE_END, CHUNK_TEXT
from app.repositories.semantic_cache_repository import TTL, sources_live
from app.repositories.semantic_repository import TRUSTED, VALID_LINK
from app.services.developer_debug import TTL_SECONDS, developer_enabled, redact
from app.services.storage_service import extraction_warning
from app.services.semantic_cache import POLICY


def require_inspector(request: Request) -> None:
    if not developer_enabled():
        raise HTTPException(404)
    if not local_configuration(request):
        raise HTTPException(403)


router = APIRouter(prefix="/api/developer", dependencies=[Depends(require_inspector)])
Limit = Annotated[int, Query(ge=1, le=50)]
Offset = Annotated[int, Query(ge=0)]
Search = Annotated[str, Query(max_length=200)]


def page(rows, limit: int, offset: int) -> dict:
    return {"items": [dict(row) for row in rows[:limit]], "offset": offset,
            "next_offset": offset + limit if len(rows) > limit else None}


def found(row):
    if row is None:
        raise HTTPException(404)
    return dict(row)


@router.get("/status")
def status(workspace: Workspace) -> dict:
    return {"enabled": True}


@router.get("/overview")
def overview(workspace: Workspace) -> dict:
    with workspace.repository.connect() as db:
        physical = {table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in
                    ("documents", "memory_items", "memory_chunks", "memory_index_docsize", "embedding_links",
                     "grounded_cache", "semantic_answer_cache", "answer_cache", "memory_export_retries")}
        eligible = dict(db.execute(f"""SELECT count(c.id) AS chunks,count(f.id) AS fts_entries,
            count(l.chunk_id) AS eligible_links,count(DISTINCT l.input_hash) AS unique_vector_links
            FROM memory_chunks c JOIN memory_items i ON i.id=c.memory_id
            LEFT JOIN document_texts d ON d.processing_key=i.processing_key
            LEFT JOIN memory_index_docsize f ON f.id=c.id
            LEFT JOIN embedding_links l ON l.chunk_id=c.id AND l.model_version=? AND {VALID_LINK}
            WHERE {TRUSTED}""", (workspace.semantic.version,)).fetchone())
        revisions = dict(db.execute("""SELECT m.revision AS memory,r.revision AS rules,s.generation AS index_generation
            FROM memory_state m,rule_state r,semantic_state s""").fetchone())
    for key, store in (("document_vectors", workspace.semantic.repository.vectors),
                       ("cache_vectors", workspace.cache.vectors)):
        try:
            physical[key] = store.inspect_count()
        except VectorStoreError:
            physical[key] = None
    return {"physical": physical, "eligible_sqlite": eligible, "revisions": revisions,
            "indexing": workspace.semantic.status(),
            "cleanup": {"ineligible_fts_entries": physical["memory_index_docsize"] - eligible["fts_entries"],
                        "snapshot_export_retries": physical["memory_export_retries"]}}


@router.get("/documents")
def documents(workspace: Workspace, q: Search = "", limit: Limit = 20, offset: Offset = 0) -> dict:
    with workspace.repository.connect() as db:
        rows = db.execute("""SELECT d.id,d.filename,d.revision,d.processing_key,t.content_sha256,
            i.id AS memory_id,coalesce(t.review_reason,i.review_reason) AS review_reason
            FROM documents d JOIN document_texts t USING(processing_key)
            LEFT JOIN memory_items i USING(processing_key)
            WHERE instr(lower(d.filename),lower(?))>0 OR CAST(d.id AS TEXT)=? OR t.content_sha256=?
            ORDER BY d.id DESC LIMIT ? OFFSET ?""", (q, q, q, limit + 1, offset)).fetchall()
    return page(rows, limit, offset)


@router.get("/documents/{document_id}")
def document(workspace: Workspace, document_id: int) -> dict:
    with workspace.repository.connect() as db:
        row = found(db.execute("""SELECT d.id,d.filename,d.revision,d.processing_key,d.byte_size,t.content_sha256,
            t.extracted_text,t.report_json,t.review_reason,i.id AS memory_id,i.review_reason AS memory_review
            FROM documents d JOIN document_texts t USING(processing_key)
            LEFT JOIN memory_items i USING(processing_key) WHERE d.id=?""", (document_id,)).fetchone())
    warning = row.pop("memory_review") or extraction_warning(row)
    report = json.loads(row.pop("report_json") or "null")
    row.update(original_url=f"/api/attachments/{document_id}", extraction_warning=warning,
               processing_status="needs_review" if warning else "extracted",
               extraction_report=report,
               extraction_methods=sorted({item["method"] for item in report if item.get("method")}) if report else None)
    return row


@router.get("/memory")
def memory(workspace: Workspace, q: Search = "", limit: Limit = 20, offset: Offset = 0) -> dict:
    with workspace.repository.connect() as db:
        rows = db.execute(f"""SELECT i.id,i.kind,i.source,i.fingerprint,i.processing_key,i.review_reason,
            {ACTIVE_SOURCE} AS source_active
            FROM memory_items i WHERE instr(lower(i.source),lower(?))>0 OR CAST(i.id AS TEXT)=?
            ORDER BY i.id DESC LIMIT ? OFFSET ?""", (q, q, limit + 1, offset)).fetchall()
    return page(rows, limit, offset)


@router.get("/memory/{memory_id}")
def memory_detail(workspace: Workspace, memory_id: int, limit: Limit = 20, offset: Offset = 0) -> dict:
    with workspace.repository.connect() as db:
        row = found(db.execute(f"""SELECT i.id,i.source,i.kind,i.fingerprint,i.processing_key,i.review_reason,
            {ACTIVE_SOURCE} AS source_active,m.metadata_json,t.extracted_text
            FROM memory_items i LEFT JOIN memory_labels m ON m.memory_id=i.id
            LEFT JOIN document_texts t ON t.processing_key=i.processing_key WHERE i.id=?""", (memory_id,)).fetchone())
        documents = db.execute("""SELECT id,filename,revision FROM documents WHERE processing_key=?
            ORDER BY id LIMIT ? OFFSET ?""", (row["processing_key"], limit + 1, offset)).fetchall()
    row["labels"] = json.loads(row.pop("metadata_json") or "null")
    row["documents"] = page(documents, limit, offset)
    return row


CHUNK_FIELDS = f"""SELECT c.id,i.id AS memory_id,i.processing_key,c.context,c.page,{CHUNK_PAGE_END} AS page_end,
    {CHUNK_TEXT} AS text,c.terms AS indexed_terms,json_extract({CHUNK_JSON},'$.origins') AS origins,
    f.id IS NOT NULL AS fts_indexed,{ACTIVE_SOURCE} AS source_active,({TRUSTED}) AS retrieval_eligible,
    l.input_hash,l.model_version,({VALID_LINK}) AS link_matches
    FROM memory_chunks c JOIN memory_items i ON i.id=c.memory_id
    LEFT JOIN document_texts d ON d.processing_key=i.processing_key
    LEFT JOIN embedding_links l ON l.chunk_id=c.id
    LEFT JOIN memory_index_docsize f ON f.id=c.id"""


@router.get("/chunks")
def chunks(workspace: Workspace, q: Search = "", memory_id: int | None = None,
           limit: Limit = 20, offset: Offset = 0) -> dict:
    with workspace.repository.connect() as db:
        rows = db.execute(f"""{CHUNK_FIELDS} WHERE (? IS NULL OR i.id=?)
            AND (instr(lower(c.terms),lower(?))>0 OR CAST(c.id AS TEXT)=?)
            ORDER BY c.id DESC LIMIT ? OFFSET ?""", (memory_id, memory_id, q, q, limit + 1, offset)).fetchall()
    return page([dict(row, text=(row["text"] or "")[:240]) for row in rows], limit, offset)


@router.get("/chunks/{chunk_id}")
def chunk(workspace: Workspace, chunk_id: int) -> dict:
    with workspace.repository.connect() as db:
        row = found(db.execute(f"{CHUNK_FIELDS} WHERE c.id=?", (chunk_id,)).fetchone())
    row["origins"] = json.loads(row["origins"] or "null")
    row["vector_id"] = row["input_hash"]
    row["vector_dimensions"] = None
    row["vector_present"] = None
    if row["model_version"]:
        namespace, _, version = row["model_version"].partition(":")
        if namespace == "input-1" and ":" in version:
            row["model_name"], _, row["model_digest"] = version.rpartition(":")
    if row["model_version"] and row["input_hash"]:
        store = workspace.semantic.repository.vectors
        try:
            row["vector_dimensions"] = len(store.read_vector(row["model_version"], row["input_hash"]))
            row["vector_present"] = True
        except VectorStoreError:
            row["vector_read_status"] = "unavailable"
    return row


@router.get("/vectors")
def vectors(workspace: Workspace, limit: Limit = 20, offset: Offset = 0) -> dict:
    version = workspace.semantic.version
    if version is None:
        return dict(page([], limit, offset), model_version=None, status="unavailable")
    repository = workspace.semantic.repository
    try:
        rows = repository.vectors.inspect_page(version, limit=limit + 1, offset=offset)
    except VectorStoreError:
        raise HTTPException(503, "Chroma index unavailable.") from None
    with workspace.repository.connect() as db:
        links = db.execute(f"""SELECT l.input_hash,count(c.id) AS links FROM embedding_links l
            JOIN memory_chunks c ON c.id=l.chunk_id JOIN memory_items i ON i.id=c.memory_id
            LEFT JOIN document_texts d ON d.processing_key=i.processing_key
            WHERE l.model_version=? AND {TRUSTED} AND {VALID_LINK}
            AND l.input_hash IN (SELECT value FROM json_each(?)) GROUP BY l.input_hash""",
                           (version, json.dumps([row["vector_id"] for row in rows]))).fetchall()
    linked = {row["input_hash"]: row["links"] for row in links}
    return dict(page([dict(row, eligible_links=linked.get(row["vector_id"], 0)) for row in rows],
                     limit, offset), model_version=version)


@router.get("/cache-stats")
def cache_stats(workspace: Workspace, limit: Limit = 20, offset: Offset = 0) -> dict:
    with workspace.repository.connect() as db:
        counts = {row[0]: row[1] for row in db.execute("""SELECT decision,count(*) FROM cache_lookups
            WHERE created_at>=unixepoch()-? GROUP BY decision""", (TTL,))}
        summary = dict(db.execute("""SELECT count(*) AS lookups,
            count(saved_ms) AS estimated_hits, round(sum(saved_ms),2) AS estimated_saved_ms,
            round(avg(lookup_ms),2) AS avg_lookup_ms, count(*) FILTER(WHERE reason='shadow_hit') AS shadow_hits
            FROM cache_lookups WHERE created_at>=unixepoch()-?""", (TTL,)).fetchone())
        rows = db.execute("""SELECT id,created_at,conversation_id,cache_id,decision,reason,lookup_ms,saved_ms,
            CASE WHEN created_at>=unixepoch()-? THEN detail_json END AS detail FROM cache_lookups
            WHERE created_at>=unixepoch()-? ORDER BY id DESC LIMIT ? OFFSET ?""",
            (TTL_SECONDS, TTL, limit+1, offset)).fetchall()
    total = summary["lookups"]
    result = page(rows, limit, offset)
    for item in result["items"]:
        item["detail"] = json.loads(item["detail"] or "null")
    summary.update(window_seconds=TTL, counts=counts,
                   hit_rate=(total-counts.get("miss",0))/total if total else None,
                   miss_rate=counts.get("miss",0)/total if total else None)
    return dict(result, summary=summary)


@router.get("/cache")
def cache_entries(workspace: Workspace, kind: Literal["exact", "semantic", "legacy"] = "exact",
                  q: Search = "", limit: Limit = 20, offset: Offset = 0) -> dict:
    queries = {
        "exact": """SELECT c.cache_key AS id,c.conversation_id,m.question,m.created_at,
            m.dependencies_json,c.response_json FROM grounded_cache c LEFT JOIN developer_exact_metadata m
            ON c.conversation_id=m.conversation_id AND c.cache_key=m.cache_key AND m.created_at>unixepoch()-?""",
        "semantic": """SELECT id,conversation_id,effective_question AS question,created_at,
            dependencies_json,response_json FROM semantic_answer_cache""",
        "legacy": """SELECT cache_key AS id,conversation_id,NULL AS question,NULL AS created_at,
            NULL AS dependencies_json,response_json FROM answer_cache""",
    }
    model, embedding = workspace.cache.models()
    with workspace.repository.connect() as db:
        state = tuple(db.execute("""SELECT m.revision,r.revision,s.generation FROM
            memory_state m,rule_state r,semantic_state s""").fetchone())
        params = (TTL_SECONDS,) if kind == "exact" else ()
        rows = db.execute(f"""SELECT * FROM ({queries[kind]})
            WHERE instr(lower(coalesce(question,'')),lower(?))>0 OR id=?
            ORDER BY created_at DESC, id, conversation_id LIMIT ? OFFSET ?""", (*params, q, q, limit + 1, offset)).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            if kind != "legacy":
                item.update(db.execute("""SELECT count(*) AS hit_count,max(created_at) AS last_hit_at
                    FROM cache_lookups WHERE cache_id=? AND decision=? AND created_at>=unixepoch()-?""",
                    (item["id"],kind,TTL)).fetchone())
            if kind == "semantic":
                profile = db.execute("SELECT intent_json,rag_ms FROM cache_profiles WHERE entry=?",
                                     (item["id"],)).fetchone()
                if profile:
                    item.update(intent=json.loads(profile["intent_json"]),rag_ms=profile["rag_ms"])
            if item["question"] is not None:
                item["question"] = redact(item["question"])
            deps = json.loads(item.pop("dependencies_json") or "null")
            expires = item["created_at"] + TTL if kind == "semantic" else None
            try:
                reply = DocumentChatResponse.model_validate_json(item.pop("response_json"))
                live = sources_live(db, reply, require_chunks=kind == "semantic")
            except ValidationError:
                reply, live = None, False
            if not live or (expires is not None and expires < time()) or (deps and deps.get("policy") != POLICY):
                validity = "invalid"
            elif deps is None or model is None or embedding is None or kind == "legacy":
                validity = "unknown"
            else:
                checks = (deps.get("memory_revision"), deps.get("rule_revision"), deps.get("generation"))
                validity = ("dependencies_match" if checks == state and deps.get("generation_model") == model
                            and deps.get("embedding_model") == embedding and reply.answer_origin == "memory"
                            and reply.evidence and reply.evidence.status == "sufficient" else "invalid")
            items.append(dict(item, answer=redact(reply.answer) if reply else None,
                              sources=[source.model_dump(exclude={"excerpt", "quote"}) for source in reply.sources] if reply else [],
                              dependencies=deps, expires_at=expires, sources_live=live, validity=validity))
    if kind == "semantic":
        eligible = {item["id"] for item in items if item["validity"] == "dependencies_match"}
        if eligible:
            try:
                present = workspace.cache.vectors.existing(embedding, eligible)
            except VectorStoreError:
                present = None
            for item in items:
                if item["id"] in eligible:
                    item["vector_present"] = item["id"] in present if present is not None else None
                    if item["vector_present"] is not True:
                        item["validity"] = "unknown" if present is None else "invalid"
    return dict(page(items, limit, offset), kind=kind)


@router.get("/turns")
def turns(workspace: Workspace, q: Search = "", conversation_id: int | None = None,
          outcome: Literal["completed", "failed", "clarification", "refusal"] | None = None,
          limit: Limit = 20, offset: Offset = 0) -> dict:
    with workspace.repository.connect() as db:
        rows = db.execute("""SELECT id,conversation_id,message_id,created_at,endpoint,status,elapsed_ms,question
            FROM developer_turns WHERE created_at>unixepoch()-? AND (? IS NULL OR conversation_id=?)
            AND (? IS NULL OR status=?) AND instr(lower(coalesce(question,'')),lower(?))>0
            ORDER BY id DESC LIMIT ? OFFSET ?""",
                          (TTL_SECONDS, conversation_id, conversation_id, outcome, outcome, q, limit + 1, offset)).fetchall()
    return page(rows, limit, offset)


@router.get("/turns/{turn_id}")
def turn_detail(workspace: Workspace, turn_id: int) -> dict:
    with workspace.repository.connect() as db:
        row = found(db.execute("SELECT * FROM developer_turns WHERE id=? AND created_at>unixepoch()-?",
                               (turn_id, TTL_SECONDS)).fetchone())
    return dict(row, debug=json.loads(row.pop("payload_json")))
