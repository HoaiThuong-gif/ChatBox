"""Run the fixed v2 QA corpus using a fresh ChatBox lifespan."""

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import re
import statistics
import subprocess
import sys
from time import perf_counter, sleep
import unicodedata
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
BASELINE_VERSION = "v2.0.0"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient
from app.main import app
from app.repositories.memory_repository import MemoryRepository
from app.services.document_service import search_terms


def fixture(name):
    return (HERE / "fixtures" / name).read_bytes()


def upload(client, name, content=None, replace=None, *, independent=False):
    files = {"document": (name, fixture(name) if content is None else content)}
    response = (client.post("/api/documents", files=files, data={"independent": "true"} if independent else None)
                if replace is None else
                client.put(f"/api/documents/{replace}", files=files))
    response.raise_for_status()
    return response.json()


def conversation(client, title):
    response = client.post("/api/conversations", json={"title": title})
    response.raise_for_status()
    return response.json()["id"]


def turn(client, cid, question, mode="grounded", document_id=None):
    start = perf_counter()
    payload = {"question": question, "mode": mode}
    if document_id is not None:
        payload["document_ids"] = str(document_id)
    response = client.post(f"/api/conversations/{cid}/turns", data=payload)
    return {"http": response.status_code, "seconds": round(perf_counter() - start, 6),
            "response": response.json()}


def normalize(value):
    value = unicodedata.normalize("NFC", value).casefold()
    value = re.sub(r"(?<=\d),(?=\d)", ".", value)
    value = re.sub(r"\bgigabytes?\b", "gb", value)
    return " ".join(value.split())


def contains(text, fact):
    return bool(re.search(r"(?<!\w)" + re.escape(normalize(fact)) + r"(?!\w)", normalize(text)))


def grade(case, result):
    reply = result["response"]
    if result["http"] != 200:
        return "FAIL", {"http_ok": False}
    answer = reply["answer"]
    sources = reply.get("sources", [])
    refusal = reply.get("answer_origin") == "insufficient" and not sources
    checks = {"refused": refusal, "refusal_matches": refusal == case["expected_refusal"]}
    if not case["expected_refusal"]:
        checks["facts_match"] = (
            all(contains(answer, fact) for fact in case["expected_facts"])
            and not any(contains(answer, fact) for fact in case.get("forbidden", []))
        )
        expected = case["expected_source"]
        checks["citations_match"] = (
            all(
                all(any(source["filename"] == target["filename"]
                        and contains(source["excerpt"], fact) for source in sources)
                    for fact in target["evidence"])
                for target in expected
            ) and (bool(expected) or not sources)
        )
        if "expected_origin" in case:
            checks["origin_matches"] = reply.get("answer_origin") == case["expected_origin"]
    status = "PASS" if all(value for key, value in checks.items() if key != "refused") else "FAIL"
    if case.get("manual"):
        status = "MANUAL_REVIEW"
    return status, checks


def demo_cases():
    expected = [
        ["tầng 3", "tòa nhà A"], ["36", "máy tính"], ["90 phút"],
        ["24 giờ", "quầy hỗ trợ"], ["Python 3.12", "Visual Studio Code", "LibreOffice"],
        ["305"], ["17:15", "ngày làm việc"], [], [], [], [],
    ]
    table = (ROOT / "demo/cau-hoi-kiem-thu.md").read_text(encoding="utf-8").splitlines()
    for index, (line, facts) in enumerate(zip(table[6:], expected, strict=True), 1):
        _, question, answer, _ = line.split("|")
        yield dict(id=f"DEMO-{index:02}", group="demo", fixture="phong-may.md",
                   question=question.strip(), mode="grounded", expected_answer=answer.strip(),
                   expected_facts=facts, expected_refusal=not facts,
                   expected_source=[{"filename": "phong-may.md", "evidence": facts}] if facts else [],
                   criterion="Đối chiếu nguyên kỳ vọng demo, facts và citation")


def index_counts():
    repo = app.state.repository
    with repo.connect() as db:
        counts = {name: db.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
                  for name in ("documents", "memory_items", "memory_chunks", "memory_index",
                               "embedding_links", "grounded_cache", "semantic_answer_cache")}
    search = app.state.semantic
    if search.version:
        counts["vectors"] = search.repository.vectors.count(search.version)
    return counts


def version_fixture(client, stage, state):
    old, new = "hoc-bong-v1.md", "hoc-bong-v2.md"
    operations = {
        "v1": lambda: upload(client, old),
        "duplicate": lambda: upload(client, old),
        "same_name": lambda: upload(client, old, fixture(new), independent=True),
        "different_name": lambda: upload(client, new),
        "replace": lambda: upload(client, old, fixture(new), replace=state["v1"]["id"]),
    }
    if stage in operations:
        state[stage] = operations[stage]()
        return state[stage]["id"]
    return None


def retrieval_trial(question, filename, evidence):
    service = app.state.semantic
    terms = search_terms(question)
    tasks = {"keyword": lambda: MemoryRepository(app.state.repository).recall(terms)[1]}
    if service.version and service.status()["mode"] == "hybrid":
        tasks["semantic"] = lambda: service.repository.neighbors(
            service.version, service.embedding.embed([question])[0], 24
        )
        tasks["hybrid"] = lambda: service.recall(question, terms)[0]
    results = {}
    for name, recall in tasks.items():
        started = perf_counter()
        rows = recall()
        ranks = [rank for rank, row in enumerate(rows, 1)
                 if row["source"] == filename
                 and all(contains(row["text"], fact) for fact in evidence)]
        results[name] = {"first_relevant_rank": min(ranks, default=None), "candidates": len(rows),
                         "seconds": perf_counter() - started,
                         "fusion_rows": sum("rrf" in row for row in rows),
                         "lexical_rank_rows": sum("lexical_rank" in row for row in rows),
                         "semantic_rank_rows": sum("semantic_rank" in row for row in rows)}
    return results


def durations(values):
    ordered = sorted(values)
    if not ordered:
        return {"n": 0}
    return {"n": len(ordered), "mean": statistics.mean(ordered),
            "median": statistics.median(ordered),
            "p95": ordered[(95 * len(ordered) + 99) // 100 - 1] if len(ordered) >= 20 else None}


def await_index(client, timeout=30):
    start = perf_counter()
    while True:
        status = client.get("/api/search/status").json()
        if status["mode"] == "hybrid" or perf_counter() - start >= timeout:
            return status
        pending_model_check = status["reason"] == "Đang kiểm tra mô hình embedding."
        if not status["model_version"] and not pending_model_check:
            return status
        sleep(0.25)


def run(output):
    cases = json.loads((HERE / "cases/v2.json").read_text(encoding="utf-8"))
    demos = list(demo_cases())
    if len(cases) != 60 or len(demos) != 11:
        raise ValueError("Expected 60 v2 cases and 11 original demo cases")
    data_dir = ROOT / (".chatbox-phase01-" + uuid4().hex)
    data_dir.mkdir()
    os.environ["CHATBOX_DATA_DIR"] = str(data_dir)
    result = {"version": BASELINE_VERSION, "revision": subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(), "cases": [], "retrieval": {},
        "versioning": {}, "runtime_dir": str(data_dir)}
    print("Isolated data:", data_dir, flush=True)
    client_options = {"base_url": "http://localhost", "client": ("127.0.0.1", 50000)}
    started = perf_counter()
    with TestClient(app, **client_options) as client:
        result["startup_seconds"] = perf_counter() - started
        result["build"] = client.get("/api/version").json()
        result["initial_search"] = client.get("/api/search/status").json()
        uploads = {file.name: upload(client, file.name) for file in sorted((HERE / "fixtures").glob("*.md"))
                   if not file.name.startswith("hoc-bong")}
        start = perf_counter()
        status = await_index(client)
        result["index_wait_seconds"] = perf_counter() - start
        result["indexed_search"] = status
        result["initial_counts"] = index_counts()
        for case in cases[:8]:
            relevant = case["expected_source"][0]
            result["retrieval"][case["id"]] = retrieval_trial(
                case["question"], relevant["filename"], relevant["evidence"]
            )
        demo = ROOT / "demo/phong-may.md"
        upload(client, demo.name, demo.read_bytes())
        demo_conversation = conversation(client, "Demo")
        version_state = {}
        for case in [*cases, *demos]:
            cid = demo_conversation if case["group"] == "demo" else conversation(client, case["id"])
            if stage := case.get("stage"):
                document_id = version_fixture(client, stage, version_state)
                result["versioning"][stage] = {
                    "upload": version_state.get(stage), "counts": index_counts(),
                    "keyword": [{key: row[key] for key in ("source", "text", "processing_key")}
                                for row in MemoryRepository(app.state.repository).recall(
                                    search_terms("GPA mã học bổng Sao Bắc"))[1]
                                if "Sao Bắc" in row["text"]],
                }
            else:
                document_id = uploads.get(case["fixture"], {}).get("id") if case.get("attach", True) else None
            if prior := case.get("prior"):
                prior_result = turn(client, cid, prior, document_id=document_id)
            else:
                prior_result = None
            actual = turn(client, cid, case["question"], case["mode"], document_id)
            status, checks = grade(case, actual)
            actual.update(case=case, status=status, checks=checks, prior=prior_result)
            result["cases"].append(actual)
            print(case["id"], status, actual["seconds"], flush=True)
        result["final_search"] = client.get("/api/search/status").json()
        result["final_counts"] = index_counts()
    started = perf_counter()
    with TestClient(app, **client_options) as restart:
        result["restart_seconds"] = perf_counter() - started
        result["restart_search"] = await_index(restart)
        result["restart_counts"] = index_counts()
    result["summary"] = dict(Counter(record["status"] for record in result["cases"]))
    result["end_to_end_seconds"] = durations([record["seconds"] for record in result["cases"]])
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("Results:", output, result["summary"], flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "BASELINE_V2_RESULTS.json")
    run(parser.parse_args().output)
