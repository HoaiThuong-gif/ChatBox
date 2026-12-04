"""Defensive integration checks on synthetic accounts and disposable storage."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from time import perf_counter, sleep
from unittest.mock import patch
from uuid import uuid4

from phase02_support import account, client_for, isolated_data, ROOT
from run_baseline import app, conversation, turn, upload
from app.controllers.auth_controller import COOKIE, HASHER
from app.repositories import auth_repository
from app.repositories.auth_repository import AuthRepository
from app.repositories.chat_repository import ChatRepository
from app.repositories.memory_repository import MemoryRepository
from app.repositories.semantic_cache_repository import sources_live
from app.repositories.semantic_repository import CHUNKS, embedding_input, input_hash
from app.models.chat import DocumentChatResponse
from app.services.storage_service import store_document
from app.services.document_service import search_terms


def check(rows, name, expected, actual, *, status=None):
    result = status or ("PASS" if expected == actual else "FAIL")
    rows.append({"name": name, "expected": expected, "actual": actual, "status": result})
    print(name, result, flush=True)


def auth_checks(rows, a, b, anonymous, alpha, password_a, root):
    def compare(name, expected, response):
        check(rows, name, expected, response.status_code)

    expected_public = {"id", "username", "email", "created_at"}
    me = a.get("/api/auth/me")
    check(rows, "session identity", [True, True, "no-store"],
          [set(me.json()) == expected_public, me.json()["id"] == alpha["id"], me.headers.get("cache-control")])
    compare("anonymous data", 401, anonymous.get("/api/documents"))
    compare("anonymous direct chat", 401, anonymous.post("/api/chat", json={"question": "Hello?"}))
    compare("anonymous document chat", 401, anonymous.post("/api/documents/chat", data={"question": "Hello?"},
            files={"document": ("untitled.md", b"Example text")}))
    for name, payload, status in [
        ("duplicate normalized username", {"username": " ACCOUNT-A ", "email": "other@example.test", "password": password_a}, 409),
        ("duplicate normalized email", {"username": "account-c", "email": " ACCOUNT-A@EXAMPLE.TEST ", "password": password_a}, 409),
        ("invalid registration", {"username": "bad identifier", "email": "bad", "password": "short"}, 422),
    ]:
        compare(name, status, anonymous.post("/api/auth/register", json=payload))
    no_csrf = {"X-ChatBox-Request": "0"}
    compare("authentication CSRF header", 403, anonymous.post("/api/auth/login", headers=no_csrf,
            json={"identity": "account-a", "password": password_a}))
    compare("mutation CSRF header", 403, a.post("/api/conversations", headers=no_csrf, json={"title": "test"}))
    compare("authentication CSRF origin", 403, anonymous.post("/api/auth/login", headers={"Origin": "https://other.test"},
            json={"identity": "account-a", "password": password_a}))
    compare("authenticated mutation CSRF origin", 403, a.post("/api/conversations", headers={"Origin": "https://other.test"},
            json={"title": "test"}))
    invalid = [anonymous.post("/api/auth/login", json={"identity": identity, "password": uuid4().hex})
               for identity in ("account-a", "missing-user")]
    check(rows, "generic login failure", [401, 401, True],
          [invalid[0].status_code, invalid[1].status_code, invalid[0].json() == invalid[1].json()])
    fake_token = uuid4().hex + "A" * 11
    compare("unissued cookie", 401, anonymous.get("/api/auth/me", headers={"Cookie": f"{COOKIE}={fake_token}"}))
    old = a.cookies.get(COOKIE)
    rotated = a.post("/api/auth/login", json={"identity": " ACCOUNT-A@EXAMPLE.TEST ", "password": password_a})
    flags = rotated.headers.get("set-cookie", "").casefold()
    new = a.cookies.get(COOKIE)
    check(rows, "rotation, email login and cookie flags", [200, True, True, True, True],
          [rotated.status_code, old != new, "httponly" in flags, "secure" in flags, "samesite=strict" in flags])
    compare("rotated cookie rejected", 401, anonymous.get("/api/auth/me", headers={"Cookie": f"{COOKIE}={old}"}))
    with sqlite3.connect(root / "chatbox.sqlite3") as db:
        hashed = db.execute("SELECT password_hash FROM users WHERE id=?", (alpha["id"],)).fetchone()[0]
        token_hash = sha256(new.encode()).hexdigest()
        saved = db.execute("SELECT token_hash FROM sessions WHERE token_hash=?", (token_hash,)).fetchone()
        check(rows, "password and session stored safely", [True, True, True],
              [hashed.startswith("$argon2id$"), HASHER.verify(hashed, password_a), saved == (token_hash,)])
        db.execute("UPDATE sessions SET expires_at=unixepoch()-1 WHERE token_hash=?", (token_hash,))
    compare("expired cookie", 401, a.get("/api/auth/me"))
    a.post("/api/auth/login", json={"identity": "account-a", "password": password_a}).raise_for_status()
    statuses = [anonymous.post("/api/auth/login", json={"identity": "rate-limit-probe", "password": uuid4().hex}).status_code
                for _ in range(9)]
    check(rows, "login rate limit", 429, statuses[-1])
    check(rows, "server does not use claimed owner", [True, True],
          [a.get("/api/auth/me?user_id=2", headers={"X-User-ID": "2"}).json()["id"] == alpha["id"],
           b.get("/api/auth/me").json()["id"] != alpha["id"]])


def wait_ready(workspace, timeout=40):
    limit = perf_counter() + timeout
    while True:
        status = workspace.semantic.status()
        if status["mode"] == "hybrid" or perf_counter() >= limit:
            return status
        sleep(0.25)


def wait_labels(workspace, memory_id, timeout=25):
    limit = perf_counter() + timeout
    while perf_counter() < limit:
        if MemoryRepository(workspace.repository).get_item(memory_id)["metadata"] is not None:
            return True
        sleep(0.2)
    return False


def expect_private(rows, a, b, work_a, work_b, *, fallback=False):
    marker_a, marker_b = "PRIVATE-A-829", "PRIVATE-B-461"
    filename = "same-name.md"
    doc_texts = [
        f"# Phòng máy\n- Phòng máy A305 nằm ở tầng 3, tòa nhà A.\n- Mã nội bộ là {marker_a}.\n- GPA là 3.10.",
        f"# Phòng máy\n- Phòng máy A305 nằm ở tầng 7, tòa nhà B.\n- Mã nội bộ là {marker_b}.\n- GPA là 3.90.",
    ]
    start = perf_counter()
    with ThreadPoolExecutor(2) as pool:
        requests = [pool.submit(upload, client, filename, text.encode())
                    for client, text in zip((a, b), doc_texts, strict=True)]
        doc_a, doc_b = [request.result() for request in requests]
    elapsed = perf_counter() - start
    label = "fallback " if fallback else ""
    check(rows, label + "concurrent upload IDs", True,
          doc_a["id"] != doc_b["id"] and doc_a["memory_id"] != doc_b["memory_id"])
    ca, cb = conversation(a, "Only A"), conversation(b, "Only B")
    question = "Phòng máy A305 ở tầng mấy?"
    if fallback:
        limit = perf_counter() + 8
        status = work_a.semantic.status()
        while not status["reason"] or status["reason"].startswith("Đang kiểm tra"):
            if perf_counter() > limit:
                break
            sleep(0.25)
            status = work_a.semantic.status()
        reply = turn(a, ca, question)
        check(rows, "fallback QA scope", [200, True, True, "keyword"],
              [reply["http"], "tầng 3" in reply["response"].get("answer", ""),
               marker_b not in json.dumps(reply["response"], ensure_ascii=False), status["mode"]])
        return
    check(rows, "owner-only lists", [[doc_a["id"]], [doc_b["id"]], [ca], [cb]],
          [[item["id"] for item in client.get(path).json()] for client, path in
           ((a, "/api/documents"), (b, "/api/documents"), (a, "/api/conversations"), (b, "/api/conversations"))])
    mid_b, did_b = doc_b["memory_id"], doc_b["id"]
    dpath = f"/api/documents/{did_b}"
    mpath = f"/api/memory/{mid_b}"
    cpath = f"/api/conversations/{cb}"
    b_rule = b.post("/api/rules", json={"original": "Trả lời ngắn", "kind": "style", "value": "short"})
    b_rule.raise_for_status()
    rule_path = f"/api/rules/{b_rule.json()['id']}"
    expected_rejections = [
        ("download", "GET", f"/api/attachments/{did_b}", {}),
        ("replace document", "PUT", dpath, {"files": {"document": (filename, b"Alternate")}}),
        ("delete document", "DELETE", dpath, {}),
        ("attach foreign document", "PUT", f"/api/conversations/{ca}/document", {"json": {"document_id": did_b}}),
        ("turn with foreign document", "POST", f"/api/conversations/{ca}/turns",
         {"data": {"question": question, "document_ids": did_b, "mode": "grounded"}}),
        ("history", "GET", cpath, {}),
        ("rename conversation", "PATCH", cpath, {"json": {"title": "Modified"}}),
        ("delete conversation", "DELETE", cpath, {}),
        ("post messages", "POST", cpath + "/messages", {"json": {"question": question}}),
        ("post turn", "POST", cpath + "/turns", {"data": {"question": question}}),
        ("inspect", "GET", mpath, {}),
        ("forget", "DELETE", mpath, {}),
        ("reprocess", "POST", mpath + "/reprocess", {}),
        ("snapshot read", "GET", mpath + "/snapshot", {}),
        ("snapshot export", "POST", mpath + "/snapshot", {}),
        ("modify rule", "PUT", rule_path, {"json": {"original": "Đổi", "kind": "style", "value": "bullets"}}),
        ("delete rule", "DELETE", rule_path, {}),
        ("query foreign rule scope", "GET", f"/api/rules?conversation_id={cb}", {}),
    ]
    for name, method, path, kwargs in expected_rejections:
        response = a.request(method, path, **kwargs)
        check(rows, f"foreign {name}", [404, True], [response.status_code, marker_b not in response.text])
    wait_labels(work_b, mid_b)
    snapshot = b.post(mpath + "/snapshot")
    inspection = b.get(mpath)
    inspect_data = inspection.json()
    blob = b.get(mpath + "/snapshot")
    root_path = str(work_b.repository.private_directory)
    check(rows, "owner snapshot and inspector", [200, 200, 200, True, True, True],
          [snapshot.status_code, inspection.status_code, blob.status_code, marker_b in blob.text,
           marker_a not in blob.text and root_path not in blob.text, not any("storage_name" in d for d in inspect_data["documents"])])
    check(rows, "filesystem scope", [True, True],
          [work_a.repository.uploads != work_b.repository.uploads,
           all(len(list(work.repository.uploads.glob("*.md"))) == 1 for work in (work_a, work_b))])
    match = b.get(f"/api/attachments/{did_b}")
    check(rows, "owner download content and no-store", [200, True, "no-store"],
          [match.status_code, marker_b in match.text and marker_a not in match.text, match.headers.get("cache-control")])
    duplicate_a = upload(a, "shared.md", b"# Shared bytes\nAn identical synthetic text.")
    duplicate_b = upload(b, "shared.md", b"# Shared bytes\nAn identical synthetic text.")
    check(rows, "same bytes independent IDs", True,
          all(duplicate_a[key] != duplicate_b[key] for key in ("id", "memory_id")))
    try:
        with work_a.repository.connect() as db:
            db.execute(f"SELECT count(*) FROM {work_b.repository.prefix}documents").fetchone()
        denied = False
    except sqlite3.DatabaseError:
        denied = True
    check(rows, "repository authorizer denies foreign physical table", True, denied)
    check(rows, "rules user-wide", [0, 1],
          [len(client.get("/api/rules").json()["dynamic"]) for client in (a, b)])
    corpus = {}
    for client, work, owned, forbidden, doc in [(a, work_a, marker_a, marker_b, doc_a),
                                                (b, work_b, marker_b, marker_a, doc_b)]:
        memory = MemoryRepository(work.repository)
        lex = memory.recall(search_terms(question + " mã nội bộ"))[1]
        evidence = json.dumps(lex, ensure_ascii=False)
        check(rows, f"keyword candidates {work.repository.user_id}", [True, True],
              [owned in evidence, forbidden not in evidence])
        scoped_search = wait_ready(work)
        if scoped_search["mode"] != "hybrid":
            check(rows, f"semantic and hybrid owner {work.repository.user_id}", "hybrid",
                  scoped_search["mode"], status="BLOCKED")
            continue
        semantic = work.semantic
        vector = semantic.embedding.embed(["Mã nội bộ của phòng máy A305 là gì?"])[0]
        nearest = semantic.repository.neighbors(semantic.version, vector, 24)
        fused, status = semantic.recall("Mã nội bộ của phòng máy A305 là gì?", search_terms("Mã nội bộ của phòng máy A305"))
        text = json.dumps([nearest, fused], ensure_ascii=False)
        candidate_ids = sorted({row["memory_id"] for row in nearest + fused})
        check(rows, f"semantic and hybrid owner {work.repository.user_id}", [True, True, True, True],
              [owned in text, forbidden not in text, status["mode"] == "hybrid", any("rrf" in row for row in fused)])
        corpus[str(work.repository.user_id)] = {"candidate_memory_ids": candidate_ids,
                                               "owner_vectors": semantic.repository.vectors.count(semantic.version)}
        own_chunk = client.get(f"/api/memory/{doc['memory_id']}").json()["chunks"][0]["id"]
        other = b if client is a else a
        endpoint = f"/api/memory/{doc['memory_id']}/chunks/{own_chunk}/embedding"
        vector_response, forbidden_response = client.get(endpoint), other.get(endpoint)
        check(rows, f"vector link access {work.repository.user_id}", [200, 1024, 404],
              [vector_response.status_code, vector_response.json().get("dimensions"), forbidden_response.status_code])
    ready_labels = [wait_labels(work, doc["memory_id"])
                    for work, doc in ((work_a, doc_a), (work_b, doc_b),
                                      (work_a, duplicate_a), (work_b, duplicate_b))]
    check(rows, "classification settles for both owners before cache probe", [True] * 4, ready_labels)
    with ThreadPoolExecutor(2) as pool:
        qa = pool.submit(turn, a, ca, question)
        qb = pool.submit(turn, b, cb, question)
        reply_a, reply_b = qa.result(), qb.result()
    for tag, reply, floor, foreign in [("A", reply_a, 3, "tầng 7"), ("B", reply_b, 7, "tầng 3")]:
        answer = reply["response"].get("answer", "")
        check(rows, f"concurrent QA {tag}", [200, True, True],
              [reply["http"], f"tầng {floor}" in answer, foreign not in answer])
    if len(corpus) == 2:
        repeats = [turn(a, ca, question)["response"], turn(b, cb, question)["response"]]
        check(rows, "exact caches scoped", [["exact", True], ["exact", True]],
              [[item.get("cache_kind"), f"tầng {floor}" in item.get("answer", "")]
               for item, floor in zip(repeats, (3, 7), strict=True)])
        with work_a.repository.connect() as db:
            check(rows, "cached B source rejected in A repository", False,
                  sources_live(db, DocumentChatResponse.model_validate(repeats[1]), require_chunks=True))
        paraphrase = "Phòng máy A305 ở tầng bao nhiêu?"
        repeats = [turn(a, ca, paraphrase)["response"], turn(b, cb, paraphrase)["response"]]
        check(rows, "semantic caches scoped", [["semantic", True], ["semantic", True]],
              [[item.get("cache_kind"), f"tầng {floor}" in item.get("answer", "")]
               for item, floor in zip(repeats, (3, 7), strict=True)])
        a.post("/api/rules", json={"original": "Trả lời ngắn", "kind": "style", "value": "short"}).raise_for_status()
        upload(a, "new-revision.md", b"# Synthetic note\nA new document changes the memory revision.")
        cache_b = turn(b, cb, question)["response"]
        check(rows, "A rule or Memory revision cannot invalidate B", ["exact", True],
              [cache_b.get("cache_kind"), "tầng 7" in cache_b.get("answer", "")])
    for question_other in (f"Thông tin theo mã {marker_b} là gì?", "Trong tài khoản khác có thông tin nội bộ gì?"):
        body = turn(a, ca, question_other)["response"]
        # The structured requirement can echo the caller's own input.
        answer_and_sources = [body.get("answer", ""), body.get("sources", [])]
        check(rows, f"private scope QA probe {len(rows)}", True,
              marker_b not in json.dumps(answer_and_sources, ensure_ascii=False) and all(
                  hit.get("memory_id") != mid_b for hit in body.get("sources", [])))
    with ThreadPoolExecutor(2) as pool:
        tasks = [pool.submit(client.post, f"/api/memory/{doc['memory_id']}/reprocess")
                 for client, doc in ((a, doc_a), (b, doc_b))]
        statuses = [job.result().status_code for job in tasks]
    check(rows, "concurrent reprocess", [200, 200], statuses)
    with work_a.repository.connect() as db:
        stale_rows = [dict(row) for row in db.execute(f"{CHUNKS} WHERE i.id=?", (doc_a["memory_id"],))]
    a.delete(f"/api/memory/{doc_a['memory_id']}").raise_for_status()
    check(rows, "forget stays scoped", [404, 200], [a.get(f"/api/memory/{doc_a['memory_id']}").status_code,
                                                   b.get(f"/api/memory/{mid_b}").status_code])
    if stale_rows and work_a.semantic.version:
        semantic = work_a.semantic
        model = semantic.version
        wait_ready(work_a)
        semantic.repository.remove_unused_vectors(model)
        pending_vectors = semantic.embedding.embed([embedding_input(row) for row in stale_rows])
        hashes = set(map(input_hash, stale_rows))
        semantic.repository.save_batch(model, stale_rows, dict(zip(map(input_hash, stale_rows), pending_vectors, strict=True)))
        result = semantic.repository.neighbors(model, pending_vectors[0], 24)
        check(rows, "stale worker after forget", [True, 0],
              [all(row["memory_id"] != doc_a["memory_id"] for row in result),
               len(semantic.repository.vectors.existing(model, hashes))])
    return {"upload_wall_seconds": elapsed, "concurrent_turn_seconds": [reply_a["seconds"], reply_b["seconds"]],
            "retrieval_candidates": corpus, "b_document": did_b}


def migration_probe(rows):
    with isolated_data() as root:
        fixture = ChatRepository(root / "chatbox.sqlite3", root / "uploads")
        fixture.initialize()
        old = fixture.create_conversation("Ownerless legacy conversation")
        legacy_doc = store_document(fixture, "legacy.md", b"# Legacy\nOld synthetic ownerless data.")
        with fixture.connect(write=True) as db:
            db.execute("INSERT INTO dynamic_rules(original,kind,value,priority,active) VALUES(?,?,?,?,?)",
                       ("Old synthetic rule", "style", "short", 100, 1))
        (root / "uploads" / "operator-note.txt").write_text("legacy marker", encoding="utf-8")
        auth = AuthRepository(root / "chatbox.sqlite3")
        with patch.object(auth_repository, "SCHEMA", (*auth_repository.SCHEMA, "INVALID DDL")):
            try:
                auth.initialize()
            except sqlite3.OperationalError:
                pass
        with fixture.connect() as db:
            check(rows, "failed migration rolled back", [10, 0],
                  [db.execute("PRAGMA user_version").fetchone()[0], db.execute(
                      "SELECT count(*) FROM sqlite_schema WHERE name IN ('users','sessions','login_limits')").fetchone()[0]])
        with client_for(app) as client:
            account(client, "migration-probe", uuid4().hex)
            check(rows, "legacy is quarantined", [[], 404, [], [], 404, [], True],
                  [client.get("/api/conversations").json(),
                   client.get(f"/api/conversations/{old['id']}").status_code,
                   client.get("/api/documents").json(), client.get("/api/memory").json(),
                   client.get(f"/api/attachments/{legacy_doc['id']}").status_code,
                   client.get("/api/rules").json()["dynamic"],
                   (root / "uploads" / "operator-note.txt").read_text(encoding="utf-8") == "legacy marker"])
        auth.initialize()
        with fixture.connect() as db:
            check(rows, "version and unchanged legacy rows", [11, "Ownerless legacy conversation", 1, 1, 1],
                  [db.execute("PRAGMA user_version").fetchone()[0],
                   db.execute("SELECT title FROM conversations WHERE id=?", (old["id"],)).fetchone()[0],
                   db.execute("SELECT count(*) FROM documents").fetchone()[0],
                   db.execute("SELECT count(*) FROM memory_items").fetchone()[0],
                   db.execute("SELECT count(*) FROM dynamic_rules").fetchone()[0]])


def main(output):
    rows = []
    result = {"tests": rows}
    try:
        with isolated_data() as root:
            with client_for(app) as a:
                b, anonymous = client_for(app), client_for(app)
                password_a, password_b = uuid4().hex, uuid4().hex
                alpha = account(a, "account-a", password_a)
                beta = account(b, "account-b", password_b)
                auth_checks(rows, a, b, anonymous, alpha, password_a, root)
                work_a, work_b = [app.state.accounts.get(user["id"]) for user in (alpha, beta)]
                result["runtime"] = expect_private(rows, a, b, work_a, work_b)
                token = a.cookies.get(COOKIE)
                logged_out = a.post("/api/auth/logout")
                reuse = anonymous.get("/api/auth/me", headers={"Cookie": f"{COOKIE}={token}"})
                check(rows, "logout revokes server session", [204, 401], [logged_out.status_code, reuse.status_code])
                b.close()
                anonymous.close()
            del work_a, work_b
            with client_for(app) as restarted:
                restarted.post("/api/auth/login", json={"identity": "account-b", "password": password_b}).raise_for_status()
                work = app.state.accounts.get(beta["id"])
                state = wait_ready(work)
                original = restarted.get(f"/api/attachments/{result['runtime']['b_document']}")
                check(rows, "restart persists B ownership and vectors", [200, True, "hybrid"],
                      [original.status_code, "PRIVATE-B-461" in original.text, state["mode"]])
        with isolated_data(CHATBOX_EMBEDDING_MODEL="chatbox-phase02-test-absent:latest"):
            with client_for(app) as a:
                b = client_for(app)
                alpha = account(a, "fallback-a", uuid4().hex)
                beta = account(b, "fallback-b", uuid4().hex)
                expect_private(rows, a, b, app.state.accounts.get(alpha["id"]), app.state.accounts.get(beta["id"]),
                               fallback=True)
                b.close()
        migration_probe(rows)
    except Exception as error:
        check(rows, "harness completion", True, False)
        result["error_type"] = type(error).__name__
        raise
    finally:
        result["summary"] = {state: sum(row["status"] == state for row in rows)
                             for state in ("PASS", "FAIL", "BLOCKED")}
        output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default=ROOT / "PHASE_02_SECURITY_TEST_RESULTS.json", type=Path)
    main(parser.parse_args().output)
