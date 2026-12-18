import json
import logging
import math
import os
import re
import sqlite3
from contextvars import ContextVar
from functools import wraps
from inspect import signature
from time import perf_counter


logger = logging.getLogger(__name__)
TTL_SECONDS = 86400
TURN_LIMIT = 100
EVENT_LIMIT = 60
PAYLOAD_LIMIT = 24000
EVIDENCE_LIMIT = 96000
CITATION_RESERVE = 12000
SECRET = re.compile(
    r"(?i)\b(?:password|passwd|mật khẩu|session[_ -]?token|authorization|cookie|api[_ -]?key)"
    r"\s*(?:[:=]|\bis\b|\blà\b)\s*(?:bearer\s+)?(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)"
    r"|\bbearer\s+[^\s,;]+|\b[A-Za-z0-9_-]{43}\b"
)
trace: ContextVar[dict | None] = ContextVar("chatbox_developer_trace", default=None)


def developer_enabled() -> bool:
    return os.environ.get("CHATBOX_DEVELOPER_INSPECTOR") == "1"


def redact(text: str) -> str:
    return SECRET.sub("[redacted]", text)


def bounded(value, on_truncate=None):
    if isinstance(value, str):
        value = redact(value)
        if len(value) > 800 and on_truncate:
            on_truncate()
        return value[:800]
    if isinstance(value, dict):
        if len(value) > 24 and on_truncate:
            on_truncate()
        return {key: bounded(item, on_truncate) for key, item in list(value.items())[:24]}
    if isinstance(value, (list, tuple)):
        if len(value) > 12 and on_truncate:
            on_truncate()
        return [bounded(item, on_truncate) for item in value[:12]]
    return value


def enabled() -> bool:
    return trace.get() is not None


def event(stage: str, **data) -> None:
    current = trace.get()
    if current is None:
        return
    if stage == "evidence_rejected":
        evidence("verification_decision", **data)
    if stage == "grounded_generation" and len(current["events"]) >= EVENT_LIMIT:
        current["events"].pop()
        current["events_truncated"] = True
    if len(current["events"]) < EVENT_LIMIT:
        current["events"].append({"stage": stage, **bounded(data, lambda: current.update(events_truncated=True))})
    else:
        current["events_truncated"] = True


def evidence(stage: str, *, start: str | None = None, **data) -> None:
    current = trace.get()
    if current is None:
        return
    structured = current["evidence_trace"]
    ids = current["_evidence_ids"]
    if start:
        ids[start] = ids.get(start, 0) + 1
        if start == "requirement":
            current["_active_retrieval"] = None
            current["_active_verification"] = None
        elif start == "retrieval":
            current["_active_verification"] = None
        current[f"_active_{start}"] = ids[start]
    record = {
        "stage": stage,
        **{f"{kind}_id": current.get(f"_active_{kind}")
           for kind in ("requirement", "retrieval", "verification")},
        **data,
    }
    excerpts = current.setdefault("_excerpt_chunks", {})
    recorded_excerpts = {}
    if "candidates" in record:
        candidates = []
        for candidate in record["candidates"][:81]:
            chunk_id, excerpt = candidate.get("chunk_id"), candidate.get("excerpt")
            if chunk_id is not None and excerpt is not None:
                if excerpts.get(chunk_id) == excerpt:
                    candidate = dict(candidate, excerpt_ref=chunk_id)
                    del candidate["excerpt"]
                else:
                    recorded_excerpts[chunk_id] = excerpt
            candidates.append(candidate)
        record["candidates"] = candidates

    def clean(value):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        if isinstance(value, str):
            value = redact(value)
            if len(value) > 800:
                structured["truncated"] = True
            return value[:800]
        if isinstance(value, dict):
            return {key: clean(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            if len(value) > 80:
                structured["truncated"] = True
            return [clean(item) for item in value[:80]]
        return value

    limit = EVIDENCE_LIMIT if stage == "final_citations" else EVIDENCE_LIMIT - CITATION_RESERVE
    if current["_evidence_bytes"] >= limit:
        structured["truncated"] = True
        return
    record = clean(record)
    size = len(json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) + 1
    if current["_evidence_bytes"] + size > limit:
        if stage == "final_citations" and record["candidates"]:
            structured["truncated"] = True
            evidence(stage, **data | {"candidates": data["candidates"][:len(record["candidates"]) // 2]})
            return
        structured["truncated"] = True
        return
    current["_evidence_bytes"] += size
    structured["records"].append(record)
    for candidate in record.get("candidates", []):
        chunk_id = candidate.get("chunk_id")
        if chunk_id in recorded_excerpts and "excerpt" in candidate:
            excerpts[chunk_id] = recorded_excerpts[chunk_id]


def evidence_source(source) -> dict:
    return {key: getattr(source, key) for key in (
        "chunk_id", "memory_id", "processing_key", "document_id", "document_revision",
        "filename", "page", "page_end", "context", "excerpt", "quote",
    )}


def link_requirement_sources(sources) -> None:
    if current := trace.get():
        for source in sources:
            current["_requirement_sources"][id(source)] = (source, current.get("_active_requirement"))


def message_saved(message_id: int) -> None:
    if current := trace.get():
        current["message_id"] = message_id


def observe_qwen(function):
    @wraps(function)
    def wrapper(*args, **kwargs):
        current = trace.get()
        if current is None:
            return function(*args, **kwargs)
        current["qwen_calls"] += 1
        started = perf_counter()
        try:
            result = function(*args, **kwargs)
        except Exception as error:
            event("qwen", status="failed", error=type(error).__name__, http=getattr(error, "status_code", None),
                  elapsed_ms=round((perf_counter() - started) * 1000, 2))
            raise
        event("qwen", status="completed", elapsed_ms=round((perf_counter() - started) * 1000, 2))
        return result
    return wrapper


def prune(db) -> None:
    db.execute("DELETE FROM developer_turns WHERE created_at <= unixepoch()-?", (TTL_SECONDS,))
    db.execute("DELETE FROM developer_exact_metadata WHERE created_at <= unixepoch()-?", (TTL_SECONDS,))


def persist(repo, endpoint, conversation_id, question, current, status, started):
    message_id = current.pop("message_id", None)
    structured = current.pop("evidence_trace")
    for key in list(current):
        if key.startswith("_"):
            del current[key]
    payload = json.dumps(current, ensure_ascii=False, separators=(",", ":"))
    while len(payload.encode("utf-8")) > PAYLOAD_LIMIT and current["events"]:
        current["events"].pop()
        current["events_truncated"] = True
        payload = json.dumps(current, ensure_ascii=False, separators=(",", ":"))
    current["evidence_trace"] = structured
    payload = json.dumps(current, ensure_ascii=False, separators=(",", ":"))
    try:
        with repo.connect(write=True) as db:
            if conversation_id is not None and not db.execute(
                "SELECT 1 FROM conversations WHERE id=?", (conversation_id,)
            ).fetchone():
                return
            prune(db)
            db.execute("""INSERT INTO developer_turns
                (conversation_id,message_id,endpoint,status,elapsed_ms,question,payload_json)
                VALUES (?,?,?,?,?,?,?)""", (conversation_id, message_id, endpoint, status,
                                           round((perf_counter() - started) * 1000, 2), bounded(question), payload))
            db.execute("DELETE FROM developer_turns WHERE id IN (SELECT id FROM developer_turns ORDER BY id DESC LIMIT -1 OFFSET ?)",
                       (TURN_LIMIT,))
    except sqlite3.DatabaseError:
        logger.warning("Could not persist developer diagnostics")


def record_documents(repo) -> None:
    records = trace.get()["evidence_trace"]["records"]
    keys = sorted({row["processing_key"] for record in records
                   for row in record.get("candidates", []) if row.get("processing_key")})
    if not keys:
        return
    try:
        with repo.connect() as db:
            rows = db.execute("""SELECT id AS document_id, filename, revision AS document_revision, processing_key
                FROM documents WHERE processing_key IN (SELECT value FROM json_each(?)) ORDER BY id""",
                (json.dumps(keys),)).fetchall()
        evidence("documents", requirement_id=None, retrieval_id=None, verification_id=None,
                 candidates=[dict(row) for row in rows])
    except sqlite3.DatabaseError:
        evidence("documents", status="NOT_AVAILABLE")


def observe_turn(local_request):
    def decorate(function):
        parameters = signature(function)

        @wraps(function)
        def wrapper(*args, **kwargs):
            if not developer_enabled():
                return function(*args, **kwargs)
            bound = parameters.bind(*args, **kwargs).arguments
            if not local_request(bound["request"]):
                return function(*args, **kwargs)
            question = bound.get("question", getattr(bound.get("payload") or bound.get("chat_request"), "question", None))
            current = {"events": [], "qwen_calls": 0, "requested_mode": bound.get("mode"),
                       "evidence_trace": {"version": 1, "records": [], "truncated": False},
                       "_evidence_ids": {}, "_evidence_bytes": 0, "_requirement_sources": {}}
            token = trace.set(current)
            started = perf_counter()
            status = "failed"
            try:
                reply = function(*args, **kwargs)
                origin = getattr(reply, "answer_origin", None)
                clarification = getattr(reply, "clarification", None)
                status = "clarification" if clarification else "refusal" if origin == "insufficient" else "completed"
                assessment = getattr(reply, "evidence", None)
                current["outcome"] = bounded({
                    "origin": origin, "answer": reply.answer, "clarification": clarification,
                    "cache_kind": getattr(reply, "cache_kind", None),
                    "sources": [{key: getattr(source, key) for key in (
                        "document_id", "document_revision", "memory_id", "chunk_id", "processing_key",
                    )} for source in getattr(reply, "sources", [])],
                    "evidence": assessment.model_dump() if assessment else None,
                })
                if documents := getattr(reply, "read_documents", []):
                    evidence("rule_published_read", documents=[
                        {"filename": doc.filename, "sections": [section.text for section in doc.sections]}
                        for doc in documents
                    ])
                cache_kind = getattr(reply, "cache_kind", None)
                current["evidence_trace"]["cache"] = {
                    "kind": cache_kind, "provenance": "NOT_AVAILABLE" if cache_kind else None,
                }
                final_sources = getattr(reply, "sources", [])
                linked = current["_requirement_sources"]
                if linked:
                    present = {id(source) for source in final_sources}
                    for source_id, (source, requirement_id) in linked.items():
                        if source_id not in present:
                            evidence("aggregation", requirement_id=requirement_id, retrieval_id=None,
                                     verification_id=None,
                                     candidates=[dict(evidence_source(source), reason="aggregation_removed")])
                evidence("final_citations", requirement_id=None, retrieval_id=None, verification_id=None,
                         candidates=[dict(evidence_source(source),
                                          requirement_id=linked[id(source)][1] if id(source) in linked else None)
                                     for source in final_sources])
                record_documents(bound["repo"])
                return reply
            except Exception as error:
                current["error"] = {"type": type(error).__name__, "http": getattr(error, "status_code", None)}
                raise
            finally:
                trace.reset(token)
                persist(bound["repo"], function.__name__, bound.get("conversation_id"), question,
                        current, status, started)

        return wrapper
    return decorate
