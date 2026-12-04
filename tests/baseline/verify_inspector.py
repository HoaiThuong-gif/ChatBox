"""Developer Inspector integration tests, using synthetic data only."""

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
from statistics import median
from time import perf_counter
from unittest.mock import patch
from urllib.error import URLError
from uuid import uuid4

from phase02_support import ROOT, account, client_for, isolated_data
from run_baseline import app, await_index, conversation, turn, upload
from verify_phase02 import wait_labels
from app.services.ollama_service import OllamaService
from app.services.semantic_search import SemanticSearch


DOC = "GPA tối thiểu là 3.10 trên thang 4.\nMã học bổng Sao Bắc là SB-142.\n".encode("utf-8")
UPDATED = DOC.replace(b"SB-142", b"SB-926").replace(b"3.10", b"3.65")
COMPOUND = "GPA tối thiểu và mã học bổng sao bắc là gì"
GPA = "GPA tối thiểu của học bổng Sao Bắc là bao nhiêu?"
CODE = "Mã học bổng Sao Bắc là gì?"


def latest(client, cid=None):
    fields = {"limit": 1}
    if cid is not None:
        fields["conversation_id"] = cid
    summary = client.get("/api/developer/turns", params=fields).json()["items"][0]
    return client.get(f"/api/developer/turns/{summary['id']}").json()


def stages(record):
    return [event["stage"] for event in record["debug"]["events"]]


def main(output):
    result = {"tests": [], "investigation": []}

    def check(name, expected, actual):
        status = "PASS" if expected == actual else "FAIL"
        result["tests"].append(dict(name=name, expected=expected, actual=actual, status=status))
        print(name, status, flush=True)

    try:
        with isolated_data(CHATBOX_DEVELOPER_INSPECTOR="0"), client_for(app) as client:
            user = account(client, "inspect-disabled", uuid4().hex)
            check("developer opt-in defaults closed", 404, client.get("/api/developer/overview").status_code)
            with patch.object(OllamaService, "generate_reply", return_value="Synthetic response."):
                client.post("/api/chat", json={"question": "Hello!"}).raise_for_status()
            workspace = app.state.accounts.get(user["id"])
            with workspace.repository.connect() as db:
                check("developer mode disabled writes no debug records", 0, db.execute(
                    "SELECT count(*) FROM developer_turns").fetchone()[0])

        with isolated_data(CHATBOX_DEVELOPER_INSPECTOR="1"), client_for(app) as a:
            b, anonymous = client_for(app), client_for(app)
            alpha = account(a, "inspector-a", uuid4().hex)
            beta = account(b, "inspector-b", uuid4().hex)
            work = app.state.accounts.get(alpha["id"])
            check("developer authentication", 401, anonymous.get("/api/developer/overview").status_code)
            check("developer loopback restriction", 403, a.get("/api/developer/overview", headers={
                "Origin": "https://other.test",
            }).status_code)
            check("developer endpoint is read only", 405, a.post("/api/developer/overview").status_code)
            doc = upload(a, "hoc-bong.md", DOC)
            duplicate = upload(a, "same-bytes.md", DOC)
            other = upload(b, "private-demo-b.md", b"# Owned by B\nSynthetic marker B.")
            room_file = ROOT / "demo/phong-may.md"
            room = upload(a, room_file.name, room_file.read_bytes())
            check("duplicate does not inflate counts", [doc["id"], "duplicate"],
                  [duplicate["id"], duplicate["operation"]])
            indexing = await_index(a)
            check("actual index reaches hybrid state", "hybrid", indexing["mode"])
            wait_labels(work, doc["memory_id"])
            wait_labels(work, room["memory_id"])
            overview = a.get("/api/developer/overview").json()
            result["overview"] = overview
            with work.repository.connect() as db:
                actual_counts = [db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in
                                 ("documents", "memory_items", "memory_chunks", "memory_index_docsize", "embedding_links")]
            check("overview matches owner SQLite tables and FTS shadow rows", actual_counts,
                  [overview["physical"][table] for table in
                   ("documents", "memory_items", "memory_chunks", "memory_index_docsize", "embedding_links")])
            check("overview matches live Chroma count", work.semantic.repository.vectors.count(work.semantic.version),
                  overview["physical"]["document_vectors"])
            first = a.get("/api/developer/documents", params={"limit": 1}).json()
            second = a.get("/api/developer/documents", params={"limit": 1, "offset": first["next_offset"]}).json()
            filtered = a.get("/api/developer/documents", params={"q": "hoc-bong"}).json()["items"]
            check("Inspector paginates and filters", [True, None, [doc["id"]]],
                  [first["items"][0]["id"] != second["items"][0]["id"], second["next_offset"],
                   [item["id"] for item in filtered]])
            payload = a.get(f"/api/developer/documents/{doc['id']}").json()
            check("document displays stored hash, text and current revision", [True, True, 1],
                  [payload["content_sha256"] == sha256(DOC).hexdigest(), "SB-142" in payload["extracted_text"], payload["revision"]])
            check("Inspector hides physical path", True,
                  not any(key in payload for key in ["path", "storage_name"]))
            chunks = a.get("/api/developer/chunks", params={"memory_id": doc["memory_id"]}).json()["items"]
            chunk = a.get(f"/api/developer/chunks/{chunks[0]['id']}").json()
            check("chunk links FTS and actual vector dimension", [1, 1024, True],
                  [chunk["fts_indexed"], chunk["vector_dimensions"], chunk["vector_present"]])
            check("physical Chroma page is bounded and linked", True, all(
                row["metadata_matches"] and row["eligible_links"] > 0
                for row in a.get("/api/developer/vectors", params={"limit": 5}).json()["items"]
            ))
            check("other account cannot inspect documents or Memory", [404, 404],
                  [a.get(f"/api/developer/documents/{other['id']}").status_code,
                   a.get(f"/api/developer/memory/{other['memory_id']}").status_code])

            cid = conversation(a, "Fresh original compound question")
            for title, question, turn_cid in [
                ("fresh compound", COMPOUND, cid),
                ("GPA alone", GPA, conversation(a, "GPA only")),
                ("code alone", CODE, conversation(a, "Code only")),
                ("same compound after both answers", COMPOUND, cid),
            ]:
                if title.startswith("same compound"):
                    turn(a, cid, GPA)
                    turn(a, cid, CODE)
                actual = turn(a, turn_cid, question)
                record = latest(a, turn_cid)
                result["investigation"].append({"title": title, "question": question, "actual": actual, "debug": record})
                check(f"debug captures actual {title}", [question, actual["response"].get("answer"),
                                                        True, True],
                      [record["question"], record["debug"]["outcome"]["answer"],
                       record["message_id"] is not None, "context_result" in stages(record)])
            normal = turn(a, conversation(a, "Normal question"), "What is the capital of France?", "normal")
            check("normal answer logs actual Qwen request", [200, "qwen", True],
                  [normal["http"], normal["response"].get("answer_origin"), latest(a)["debug"]["qwen_calls"] >= 1])
            clarification = turn(a, conversation(a, "Fresh follow-up"), "Thế còn cái đó?")
            trace = latest(a)
            check("clarification stops before routing and retrieval", [True, "clarification", False, False],
                  [bool(clarification["response"].get("clarification")), trace["status"],
                   "routing" in stages(trace), "keyword" in stages(trace)])
            cid = conversation(a, "Room QA cache")
            question = "Phòng máy A305 ở tầng mấy?"
            equivalent = "Phòng máy A305 ở tầng bao nhiêu?"
            cache_events = []
            for query in (question, question, question, equivalent):
                turn(a, cid, query)
                cache_events.append(next(event for event in latest(a, cid)["debug"]["events"] if event["stage"] == "cache_lookup"))
            result["cache_events"] = cache_events
            check("cache miss, exact hit and semantic hit observed", [None, True, "semantic"],
                  [cache_events[0]["hit"], any(item["hit"] == "exact" for item in cache_events), cache_events[-1]["hit"]])
            exact = a.get("/api/developer/cache?kind=exact").json()["items"]
            semantic = a.get("/api/developer/cache?kind=semantic").json()["items"]
            check("Inspector reads current cache timestamps and dependencies", [True, True], [
                any(row["dependencies"] and row["created_at"] and row["validity"] == "dependencies_match" for row in exact),
                any(row["expires_at"] and row["vector_present"] for row in semantic),
            ])
            check("other account cannot see A cache and trace", [[], 404],
                  [b.get("/api/developer/cache?kind=exact").json()["items"], b.get(f"/api/developer/turns/{trace['id']}").status_code])
            replaced = a.put(f"/api/documents/{doc['id']}", files={"document": ("hoc-bong.md", UPDATED)})
            current = a.get(f"/api/developer/documents/{doc['id']}").json()
            check("Inspector shows activated replacement", [200, 2, True, False],
                  [replaced.status_code, current["revision"], "SB-926" in current["extracted_text"], "SB-142" in current["extracted_text"]])
            check("retire invalidates exact and semantic entries", [[], []],
                  [a.get(f"/api/developer/cache?kind={kind}").json()["items"] for kind in ("exact", "semantic")])
            a.delete(f"/api/documents/{doc['id']}").raise_for_status()
            check("deleted document no longer in Inspector", 404,
                  a.get(f"/api/developer/documents/{doc['id']}").status_code)

            with patch("app.services.ollama_service.urlopen", side_effect=URLError("synthetic offline")):
                failure = a.post("/api/chat", json={"question": "A simple question."})
            failed = latest(a)
            check("Ollama failure records failed call without response body", [503, "failed", 1, True],
                  [failure.status_code, failed["status"], failed["debug"]["qwen_calls"],
                   any(event["stage"] == "qwen" and event["status"] == "failed" for event in failed["debug"]["events"])])

            with patch.object(OllamaService, "generate_reply", return_value="Synthetic response."):
                samples = {"on": [], "off": []}
                responses = set()
                for _ in range(12):
                    for switch in ("off", "on"):
                        with patch.dict("os.environ", {"CHATBOX_DEVELOPER_INSPECTOR": "1" if switch == "on" else "0"}):
                            start = perf_counter()
                            response = a.post("/api/chat", json={"question": "Quick benchmark."})
                            samples[switch].append(round((perf_counter() - start) * 1000, 3))
                            responses.add(response.text)
                check("debug toggle preserves observed response in controlled probe", 1, len(responses))
                result["overhead_ms"] = {switch: {"samples": data, "median": median(data)} for switch, data in samples.items()}
            with work.repository.connect(write=True) as db:
                db.execute("UPDATE developer_turns SET created_at=0 WHERE id=?", (failed["id"],))
            check("expired trace is inaccessible", 404, a.get(f"/api/developer/turns/{failed['id']}").status_code)
            b.close()
            anonymous.close()

        with isolated_data(CHATBOX_DEVELOPER_INSPECTOR="1", CHATBOX_EMBEDDING_MODEL="phase0405-absent-model"):
            with client_for(app) as client:
                account(client, "inspect-fallback", uuid4().hex)
                upload(client, "hoc-bong.md", DOC)
                cid = conversation(client, "Keyword-only")
                actual = turn(client, cid, CODE)
                captured = latest(client, cid)
                check("keyword fallback records unexecuted semantic search", [200, "keyword", True, False],
                      [actual["http"], actual["response"].get("search_status"),
                       any(x["stage"] == "semantic" and x.get("status") == "skipped" for x in captured["debug"]["events"]),
                       "hybrid" in stages(captured)])
                refusal = turn(client, cid, "Mã nội bộ IZQ-999 là gì?")
                check("grounds refusal without synthetic evidence", ["insufficient", "refusal"],
                      [refusal["response"].get("answer_origin"), latest(client, cid)["status"]])
        with isolated_data(CHATBOX_DEVELOPER_INSPECTOR="1"), patch.object(SemanticSearch, "start", return_value=()):
            with client_for(app) as client:
                account(client, "inspect-index-pending", uuid4().hex)
                upload(client, "hoc-bong.md", DOC)
                cid = conversation(client, "Index pending")
                actual = turn(client, cid, CODE)
                search = client.get("/api/developer/overview").json()["indexing"]
                check("pending indexing falls back and trace skips semantic search", [200, "keyword", 0, True, True],
                      [actual["http"], actual["response"].get("search_status"), search["indexed_chunks"],
                       search["total_chunks"] > 0,
                       any(event["stage"] == "semantic" and event.get("status") == "skipped"
                           for event in latest(client, cid)["debug"]["events"])])
    except Exception as error:
        check("inspector test harness completion", "completed", type(error).__name__)
        raise
    finally:
        result["summary"] = dict(Counter(item["status"] for item in result["tests"]))
        output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return "FAIL" not in result["summary"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "PHASE_04_05_TEST_RESULTS.json")
    options = parser.parse_args()
    raise SystemExit(0 if main(options.output) else 1)
