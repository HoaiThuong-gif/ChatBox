"""Document lifecycle probes against isolated authenticated accounts."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from phase02_support import CSRF, ROOT, account, client_for, isolated_data
from run_baseline import app, conversation, turn, upload
from app.repositories.memory_repository import MemoryRepository
from app.repositories.chroma_repository import VectorStoreError
from app.services.document_service import search_terms
from app.services.semantic_search import EmbeddingError
from app.services import storage_service
from app.services import memory_service

NAME = "hoc-bong.md"
V1 = "# Học bổng Sao Bắc\n- GPA tối thiểu là 3.10 trên thang 4.\n- Mã học bổng Sao Bắc là SB-142.".encode()
V2 = "# Học bổng Sao Bắc\n- GPA tối thiểu là 3.65 trên thang 4.\n- Mã học bổng Sao Bắc là SB-926.".encode()
QUESTION = "Mã học bổng Sao Bắc là gì?"


def wait_for(call, predicate=bool, timeout=24):
    deadline = monotonic() + timeout
    while True:
        value = call()
        if predicate(value) or monotonic() >= deadline:
            return value
        sleep(0.3)


def replace(client, doc_id, data=V2, *, revision=1, name=NAME):
    return client.put(f"/api/documents/{doc_id}", data={"expected_revision": str(revision)},
                      files={"document": (name, data)})


def recall(work, text=QUESTION):
    return MemoryRepository(work.repository).recall(search_terms(text))[1]


def inventory(work):
    with work.repository.connect() as db:
        counts = {table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in
                  ("document_texts", "memory_items", "memory_chunks", "memory_index", "embedding_links",
                   "grounded_cache", "semantic_answer_cache")}
        docs = [dict(row) for row in db.execute("""SELECT d.id,d.revision,d.storage_name,t.content_sha256
            FROM documents d JOIN document_texts t USING(processing_key) ORDER BY d.id""")]
        memories = [dict(row) for row in db.execute("SELECT id,fingerprint,processing_key,review_reason FROM memory_items ORDER BY id")]
    counts["chroma_vectors"] = (work.semantic.repository.vectors.count(work.semantic.version)
                                if work.semantic.version else None)
    return {"counts": counts, "documents": docs, "memory": memories, "keyword": recall(work),
            "files": sorted(path.name for path in work.repository.uploads.glob("*.md")),
            "snapshots": sorted(path.name for path in work.snapshots.directory.glob("*.json"))}


def exercise(check, evidence):
    password = uuid4().hex
    with isolated_data(), client_for(app) as a:
        b = client_for(app)
        uid = account(a, "phase03-a", password)["id"]
        bid = account(b, "phase03-b", uuid4().hex)["id"]
        work = app.state.accounts.get(uid)
        other = app.state.accounts.get(bid)
        original = upload(a, NAME, V1)
        other_doc = upload(b, NAME, V1)
        key = original["id"]
        attempt = a.post("/api/documents", files={"document": (NAME, V2)})
        check("same-name conflict", (409, "document_name_conflict"), (attempt.status_code, attempt.json().get("code")))
        check("same bytes and aliases deduplicate", (key, key, "duplicate"),
              (upload(a, NAME, V1)["id"], upload(a, "alias.md", V1)["id"], upload(a, "alias.md", V1)["operation"]))
        unrelated = upload(a, "unrelated.md", b"# Cafe\nOpen on weekdays.")
        check("different content and name create independent document", True, unrelated["id"] != key)
        check("owner IDs differ despite same bytes", True, other_doc["id"] != key)
        check("foreign replace", 404, replace(a, other_doc["id"]).status_code)
        check("foreign delete", 404, a.delete(f"/api/documents/{other_doc['id']}").status_code)
        check("unchanged replacement", "unchanged", replace(a, key, V1).json().get("operation"))
        status = wait_for(work.semantic.status, lambda state: state["mode"] == "hybrid")
        if status["mode"] != "hybrid":
            raise VectorStoreError("Live BGE-M3 and Chroma are required for the lifecycle run")
        evidence["before"] = inventory(work)
        b_before = other.repository.list_documents()
        mid = original["memory_id"]
        cid = conversation(a, "Old context")
        before = turn(a, cid, QUESTION)
        evidence["answer_before"] = before
        check("old source before replacement", True, "SB-142" in before["response"].get("answer", ""))
        paraphrase = QUESTION.removesuffix("là gì?") + "có nghĩa là gì?"
        evidence["cache_before"] = [turn(a, cid, variant)["response"].get("cache_kind")
                                    for variant in (QUESTION, QUESTION, paraphrase)]
        for name, injection, code in (
            ("extraction", patch.object(storage_service, "prepare_document", side_effect=ValueError("synthetic extraction failure")), 400),
            ("embedding", patch.object(storage_service, "_stage_vectors", side_effect=EmbeddingError("synthetic model failure")), 503),
            ("vector store", patch.object(work.semantic.repository.vectors, "upsert", side_effect=VectorStoreError("synthetic store failure")), 503),
            ("SQLite transaction", patch.object(work.repository, "retire_document", side_effect=sqlite3.OperationalError("synthetic rollback")), 500),
        ):
            if name == "SQLite transaction":
                failure_client = TestClient(app, base_url="https://localhost", headers=CSRF, cookies=a.cookies,
                                            raise_server_exceptions=False)
                with injection:
                    response = replace(failure_client, key)
                failure_client.close()
            else:
                with injection:
                    response = replace(a, key)
            check(f"rollback after {name} failure (fault injection)", (code, 1, True),
                  (response.status_code, a.get("/api/documents").json()[-1]["revision"],
                   any("SB-142" in row["text"] for row in recall(work))))
        entered, release = Event(), Event()
        stage_vectors = storage_service._stage_vectors

        def hold_stage(semantic, item):
            if semantic is work.semantic:
                entered.set()
                if not release.wait(20):
                    raise TimeoutError("Embedding test gate")
            return stage_vectors(semantic, item)

        with ThreadPoolExecutor(2) as pool, patch.object(storage_service, "_stage_vectors", side_effect=hold_stage):
            first = pool.submit(replace, a, key)
            second = pool.submit(replace, a, key)
            try:
                check("replacement enters staging", True, entered.wait(8))
                check("staging retains only old evidence", (True, False),
                      (any("SB-142" in row["text"] for row in recall(work)),
                       any("SB-926" in row["text"] for row in recall(work))))
                during = turn(a, conversation(a, "During replacement"), QUESTION)
                check("chat during staging can use old revision", True, "SB-142" in during["response"].get("answer", ""))
            finally:
                release.set()
            responses = [first.result(), second.result()]
        check("two competing revisions", [200, 409], sorted(response.status_code for response in responses))
        current = next(response.json() for response in responses if response.status_code == 200)
        check("activation keeps ID and publishes revision 2 ready", (key, 2, "ready"),
              (current["id"], current["revision"], current["index_status"]))
        evidence["after"] = inventory(work)
        check("old Memory item retired", 404, a.get(f"/api/memory/{mid}").status_code)
        check("old text hash removed", False, sha256(V1).hexdigest() in json.dumps(evidence["after"]))
        query = search_terms(QUESTION)
        vector = work.semantic.embedding.embed([QUESTION])[0]
        candidates = {
            "keyword": recall(work),
            "semantic": work.semantic.repository.neighbors(work.semantic.version, vector, 24),
            "hybrid": work.semantic.recall(QUESTION, query)[0],
        }
        evidence["candidate_evidence_after"] = candidates
        for method, rows in candidates.items():
            texts = " ".join(row["text"] for row in rows)
            check(f"{method} current-only evidence", (False, True), ("SB-142" in texts, "SB-926" in texts))
        after = turn(a, cid, QUESTION)
        history = a.get(f"/api/conversations/{cid}").json()
        evidence["answer_after"] = after
        check("old thread uses new evidence and no old cache", (True, False, None),
              ("SB-926" in after["response"].get("answer", ""), "SB-142" in after["response"].get("answer", ""),
               after["response"].get("cache_kind")))
        both = turn(a, cid, "Mã nào đang hiện hành, SB-142 hay SB-926?")
        evidence["both_codes_question"] = both
        check("asking about both codes cannot deliver the retired code as current", [True, False], [
            "SB-926" in both["response"].get("answer", ""), "SB-142" in both["response"].get("answer", ""),
        ])
        check("historical statement retained without active sources", True, any(
            "SB-142" in message["content"] and not message["sources"] for message in history["messages"] if message["role"] == "assistant"
        ))
        check("other account unchanged", b_before, other.repository.list_documents())
        check("reprocess current Memory", 200, a.post(f"/api/memory/{current['memory_id']}/reprocess").status_code)
        check("reprocess does not increment content revision", 2, next(
            doc["revision"] for doc in a.get("/api/documents").json() if doc["id"] == key))
        # Replacing an independent logical document with bytes already owned by A shares one Memory source.
        shared = replace(a, unrelated["id"]).json()
        check("one Memory shared by current documents", current["memory_id"], shared.get("memory_id"))
        check("delete one shared source", 204, a.delete(f"/api/documents/{key}").status_code)
        check("remaining independent source retains knowledge", True, any("SB-926" in row["text"] for row in recall(work)))
        check("delete last shared source", 204, a.delete(f"/api/documents/{unrelated['id']}").status_code)
        check("repeated delete", 404, a.delete(f"/api/documents/{unrelated['id']}").status_code)
        evidence["after_deletion"] = wait_for(lambda: inventory(work), lambda state: (
            not state["snapshots"] and not state["files"] and state["counts"]["chroma_vectors"] == 0))
        check("SQLite, FTS, Chroma, snapshots and uploads cleaned", True,
              all(value == 0 for value in evidence["after_deletion"]["counts"].values())
              and not evidence["after_deletion"]["files"] and not evidence["after_deletion"]["snapshots"])
        check("deletion leaves other account bytes unchanged", V1.decode(),
              b.get(f"/api/attachments/{other_doc['id']}").text)
        b.close()


def recovery_and_migration(check, evidence):
    password = uuid4().hex
    password_b = uuid4().hex
    with isolated_data() as root:
        with client_for(app) as a:
            b = client_for(app)
            uid = account(a, "migration-a", password)["id"]
            bid = account(b, "migration-b", password_b)["id"]
            work = app.state.accounts.get(uid)
            original = upload(a, NAME, V1)
            other = upload(b, NAME, V1)
            stage = b.post(f"/api/memory/{other['memory_id']}/snapshot")
            check("B snapshot before migration", 200, stage.status_code)
            key, mid = original["id"], original["memory_id"]
            with work.repository.connect() as db:
                path_old = work.repository.upload_path(work.repository.require_document(db, key)["storage_name"])
            processed = storage_service.prepare_document(NAME, V2)
            # Recreate the Phase 02 data pattern, where Memory V1 was left active after a document changed.
            current_file = work.repository.uploads / f"{uuid4().hex}.md"
            current_file.write_bytes(V2)
            with work.repository.connect(write=True) as db:
                work.repository.save_processed_document(db, processed)
                db.execute("""UPDATE documents SET processing_key=?,revision=2,storage_name=?,byte_size=?
                    WHERE id=?""", (processed["processing_key"], current_file.name, len(V2), key))
                chunks = [storage_service.DocumentChunk(**row) for row in json.loads(processed["chunks_json"])]
                MemoryRepository(work.repository).learn_items(db, None, [storage_service.document_memory_item(
                    NAME, processed["processing_key"], chunks)])
            with sqlite3.connect(root / "chatbox.sqlite3") as db:
                for owner in (uid, bid):
                    db.execute(f"DROP INDEX account_{owner}_document_texts_by_content_hash")
            b.close()
        del work
        with client_for(app) as a:
            a.post("/api/auth/login", json={"identity": "migration-a", "password": password}).raise_for_status()
            b = client_for(app)
            b.post("/api/auth/login", json={"identity": "migration-b", "password": password_b}).raise_for_status()
            work = app.state.accounts.get(uid)
            item = a.get(f"/api/memory/{mid}").json()
            before_repeat = work.semantic.memory.current_revision()
            work.repository.initialize()
            check("namespace migration is idempotent", before_repeat, work.semantic.memory.current_revision())
            check("migration quarantines ambiguous A knowledge without deleting rows", [True, False, False, True], [
                bool(item["review_reason"]), bool(item["can_reprocess"]), any("SB-142" in row["text"] for row in recall(work)),
                any("SB-926" in row["text"] for row in recall(work)),
            ])
            check("migration retains B active bytes and Memory", [V1.decode(), True],
                  [b.get(f"/api/attachments/{other['id']}").text,
                   any("SB-142" in row["text"] for row in recall(app.state.accounts.get(bid)))])
            check("restart cleans unreferenced upload while retaining current bytes", [True, V2.decode()],
                  [wait_for(lambda: not path_old.is_file()), a.get(f"/api/attachments/{key}").text])

            cid = conversation(a, "Race with an older grounded answer")
            entered, release = Event(), Event()
            original_answers = memory_service.answer_requirements

            def pause_once(repo, question, *args, **kwargs):
                result = original_answers(repo, question, *args, **kwargs)
                if not entered.is_set():
                    entered.set()
                    if not release.wait(24):
                        raise TimeoutError("Chat activation gate")
                return result

            with ThreadPoolExecutor(1) as pool, patch.object(memory_service, "answer_requirements", side_effect=pause_once):
                answer = pool.submit(turn, a, cid, QUESTION)
                try:
                    check("old chat reaches publication gate", True, entered.wait(12))
                    replacement = replace(a, key, V1, revision=2)
                    check("activate during in-flight chat", 200, replacement.status_code)
                finally:
                    release.set()
                concurrent_reply = answer.result()
            evidence["chat_after_activation"] = concurrent_reply
            check("in-flight turn cannot publish prior source", True, concurrent_reply["http"] == 409 or
                  "SB-926" not in concurrent_reply["response"].get("answer", ""))

            entered, release = Event(), Event()
            stage_vectors = storage_service._stage_vectors

            def pause_stage(semantic, item):
                if semantic is work.semantic:
                    entered.set()
                    if not release.wait(24):
                        raise TimeoutError("Delete replacement gate")
                return stage_vectors(semantic, item)

            with ThreadPoolExecutor(1) as pool, patch.object(storage_service, "_stage_vectors", side_effect=pause_stage):
                pending = pool.submit(replace, a, key, V2, revision=3)
                try:
                    check("replacement waits in stage before delete", True, entered.wait(9))
                    replaced_b = replace(b, other["id"])
                    check("B can publish while A is staging", [200, 2],
                          [replaced_b.status_code, replaced_b.json().get("revision")])
                    check("delete while preparing a replacement", 204, a.delete(f"/api/documents/{key}").status_code)
                finally:
                    release.set()
                denied = pending.result()
            check("deleted ID cannot reactivate from a stale stage", [404, []],
                  [denied.status_code, recall(work)])
            b_work = app.state.accounts.get(bid)
            wait_for(b_work.semantic.status, lambda value: value["mode"] == "hybrid")
            vectors, model = b_work.semantic.repository.vectors, b_work.semantic.version
            staged_hash = sha256(b"uncommitted-activation-vector").hexdigest()
            with vectors.lock:
                vectors.upsert(model, {staged_hash: b_work.semantic.embedding.embed(["Synthetic staged content."])[0]})
                check("unlinked staging vector exists before simulated restart", [staged_hash],
                      sorted(vectors.existing(model, {staged_hash})))
                # Reset the worker bookkeeping to emulate stopping before the next cleanup pass.
                b_work.semantic.stop.set()
            b.close()
        # Retain the old owner facade to exercise explicit shutdown independently
        # of garbage collection. A late worker must not reopen the closed store.
        try:
            vectors.existing(model, {staged_hash})
        except VectorStoreError:
            retired_store_closed = True
        else:
            retired_store_closed = False
        check("shutdown prevents the old owner from reopening Chroma", True, retired_store_closed)
        with client_for(app) as b:
            b.post("/api/auth/login", json={"identity": "migration-b", "password": password_b}).raise_for_status()
            work = app.state.accounts.get(bid)
            search = wait_for(work.semantic.status, lambda value: value["mode"] == "hybrid")
            cleaned = wait_for(lambda: not work.semantic.repository.vectors.existing(model, {staged_hash}))
            check("restart prunes abandoned staging and preserves committed revision", [True, "hybrid", V2.decode()],
                  [cleaned, search["mode"], b.get(f"/api/attachments/{other['id']}").text])


def forget_and_relearn(check):
    with isolated_data(), client_for(app) as client:
        account(client, "phase03-forget", uuid4().hex)
        doc = upload(client, NAME, V1)
        memory_id = doc["memory_id"]
        client.delete(f"/api/memory/{memory_id}").raise_for_status()
        duplicate = upload(client, "same-forgotten-bytes.md", V1)
        check("duplicate upload cannot silently relearn forgotten content", ["duplicate", None, []],
              [duplicate["operation"], duplicate["memory_id"], client.get("/api/memory").json()])
        check("forgotten Memory cannot reprocess", 404,
              client.post(f"/api/memory/{memory_id}/reprocess").status_code)
        reply = turn(client, conversation(client, "Explicit learning"), "Hãy học tài liệu này.", document_id=doc["id"])
        check("explicit learning can restore knowledge", [200, 1], [reply["http"], len(client.get("/api/memory").json())])


def cleanup_retry(check):
    with isolated_data(), client_for(app) as client:
        user = account(client, "phase03-cleanup", uuid4().hex)
        work = app.state.accounts.get(user["id"])
        doc = upload(client, NAME, V1)
        wait_for(work.semantic.status, lambda state: state["mode"] == "hybrid")
        with work.repository.connect() as db:
            old = work.repository.upload_path(work.repository.require_document(db, doc["id"])["storage_name"])
        with patch.object(work.repository, "remove_upload", return_value=None):
            updated = replace(client, doc["id"])
            check("file cleanup failure leaves retired bytes inaccessible", [200, True, V2.decode(), False],
                  [updated.status_code, old.is_file(), client.get(f"/api/attachments/{doc['id']}").text,
                   any("SB-142" in row["text"] for row in recall(work))])
        check("cleanup retries file and prunes vectors after replacement", True, wait_for(
            lambda: not old.is_file() and work.semantic.repository.vectors.count(work.semantic.version) == 2))


def main(output):
    data = {"tests": [], "evidence": {}}

    def check(name, expected, actual):
        status = "PASS" if expected == actual else "FAIL"
        data["tests"].append({"name": name, "expected": expected, "actual": actual, "status": status})
        print(name, status, flush=True)

    try:
        exercise(check, data["evidence"])
        recovery_and_migration(check, data["evidence"])
        forget_and_relearn(check)
        cleanup_retry(check)
    except Exception as error:
        check("lifecycle harness completed", "completed", type(error).__name__)
        raise
    finally:
        data["summary"] = dict(Counter(test["status"] for test in data["tests"]))
        output.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return not data["summary"].get("FAIL")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "PHASE_03_TEST_RESULTS.json")
    raise SystemExit(0 if main(parser.parse_args().output) else 1)
