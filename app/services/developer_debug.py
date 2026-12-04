import json
import logging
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


def bounded(value):
    if isinstance(value, str):
        return redact(value)[:800]
    if isinstance(value, dict):
        return {key: bounded(item) for key, item in list(value.items())[:24]}
    if isinstance(value, (list, tuple)):
        return [bounded(item) for item in value[:12]]
    return value


def enabled() -> bool:
    return trace.get() is not None


def event(stage: str, **data) -> None:
    current = trace.get()
    if current is None:
        return
    if len(current["events"]) < EVENT_LIMIT:
        current["events"].append({"stage": stage, **bounded(data)})
    else:
        current["events_truncated"] = True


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
    payload = json.dumps(current, ensure_ascii=False, separators=(",", ":"))
    while len(payload.encode("utf-8")) > PAYLOAD_LIMIT and current["events"]:
        current["events"].pop()
        current["events_truncated"] = True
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
            current = {"events": [], "qwen_calls": 0, "requested_mode": bound.get("mode")}
            token = trace.set(current)
            started = perf_counter()
            status = "failed"
            try:
                reply = function(*args, **kwargs)
                origin = getattr(reply, "answer_origin", None)
                clarification = getattr(reply, "clarification", None)
                status = "clarification" if clarification else "refusal" if origin == "insufficient" else "completed"
                evidence = getattr(reply, "evidence", None)
                current["outcome"] = bounded({
                    "origin": origin, "answer": reply.answer, "clarification": clarification,
                    "cache_kind": getattr(reply, "cache_kind", None),
                    "sources": [{key: getattr(source, key) for key in (
                        "document_id", "document_revision", "memory_id", "chunk_id", "processing_key",
                    )} for source in getattr(reply, "sources", [])],
                    "evidence": evidence.model_dump() if evidence else None,
                })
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
