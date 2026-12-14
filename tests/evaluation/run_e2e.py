"""Capture the historical 71-case replay and eight-case stability sample."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
from importlib.metadata import version
import json
from pathlib import Path
import sqlite3
import shutil
import subprocess
import sys
from time import monotonic, perf_counter, sleep
from unittest.mock import patch
from uuid import uuid4

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/baseline")]

from app.repositories.semantic_cache_repository import TTL
from app.repositories.semantic_repository import MIN_SIMILARITY
from app.services.ollama_service import OLLAMA_MODEL
from app.services.semantic_cache import POLICY
from app.services.semantic_search import (
    KEYWORD_WEIGHT, LEXICAL_FUSION_LIMIT, RELATIVE_WINDOW, RRF_CONSTANT,
    SEMANTIC_TOP_K, SEMANTIC_WEIGHT, OllamaEmbedding,
)
from phase02_support import account, client_for
from run_baseline import app, conversation, demo_cases, turn, upload, version_fixture
from verify_inspector import latest

SIDECAR = HERE / "datasets/e2e_references.jsonl"
BASELINE = HERE.parent / "baseline/cases/v2.json"
MANIFEST = HERE / "e2e_reference_manifest.json"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, data):
    pending = path.with_suffix(path.suffix + ".partial")
    pending.write_bytes((json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
    pending.replace(path)


def file_hash(path):
    return sha256(path.read_bytes()).hexdigest()


def fixture_path(name):
    return ROOT / "demo/phong-may.md" if name == "phong-may.md" else HERE.parent / "baseline/fixtures" / name


def inputs():
    cases = read_json(BASELINE) + list(demo_cases())
    references = [json.loads(line) for line in SIDECAR.read_bytes().splitlines()]
    manifest = read_json(MANIFEST)
    ids = [case["id"] for case in cases]
    if not (len(ids) == len(set(ids)) == 71 and ids == [ref["case_id"] for ref in references]
            and ids == [item["case_id"] for item in manifest["items"]]):
        raise ValueError("Sidecar, baseline and manifest ID mismatch")
    for case, ref in zip(cases, references, strict=True):
        if (case["question"], case["mode"], case.get("prior")) != (ref["question"], ref["mode"], ref["prior_context"]):
            raise ValueError(f"Question, mode or prior mismatch for {case['id']}")
        if not ref["reference_answers"] or not all(answer["text"].strip() for answer in ref["reference_answers"]):
            raise ValueError(f"Missing reference text for {case['id']}")
        if case["expected_refusal"] != (ref["expected_behavior"]["kind"] == "refuse"):
            raise ValueError(f"Refusal contract mismatch for {case['id']}")
        facts = {fact["requirement_id"] for fact in ref["required_facts"]}
        if len(facts) != len(ref["required_facts"]) or facts != set(ref["requirement_references"]):
            raise ValueError(f"Invalid requirements for {case['id']}")
        sources = {source["id"]: source for source in ref["fixture_refs"]}
        for item in sources.values():
            if file_hash(fixture_path(item["fixture_file"])) != item["sha256"]:
                raise ValueError(f"Fixture changed for {case['id']}")
        for citation in ref["citation_contract"]:
            fixture = sources[citation["source_id"]]
            content = fixture_path(fixture["fixture_file"]).read_text(encoding="utf-8")
            if citation["requirement_id"] not in facts or not all(witness in content for witness in citation["witnesses"]):
                raise ValueError(f"Invalid citation witness for {case['id']}")
        if calc := ref["calculation"]:
            left, right = (int(item["value"]) for item in calc["operands"])
            result = left + right if calc["operator"] == "+" else left - right
            if result != int(calc["result"]["value"]):
                raise ValueError(f"Invalid arithmetic reference for {case['id']}")
    return cases, {ref["case_id"]: ref for ref in references}, manifest["priority_review"]


def now():
    return datetime.now(timezone.utc).isoformat()


def api(client, route):
    response = client.get(route)
    response.raise_for_status()
    return response.json()


def environment():
    service = OllamaEmbedding("bge-m3")
    tags = service.request("/tags", timeout=5)["models"]
    embedding_version = service.version()
    vector, = service.embed(["Kiểm tra môi trường đánh giá ChatBox."], timeout=30)
    policy_path = HERE / "policy.json"
    policy = read_json(policy_path)
    if embedding_version != policy["model"] or len(vector) != policy["dimension"]:
        raise ValueError("Live embedding differs from the frozen evaluation policy")
    models = {item["name"]: {key: item[key] for key in ("digest", "details")}
              for item in tags if item["name"] in {"bge-m3:latest", OLLAMA_MODEL}}
    if OLLAMA_MODEL not in models:
        raise ValueError(f"Generation model missing: {OLLAMA_MODEL}")
    return {
        "git_branch": subprocess.check_output(["git", "branch", "--show-current"], text=True).strip(),
        "git_head": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
        "sidecar_sha256": file_hash(SIDECAR), "baseline_sha256": file_hash(BASELINE),
        "policy_sha256": file_hash(policy_path), "dataset_hashes": policy["dataset_hashes"],
        "runner_sha256": file_hash(Path(__file__)),
        "python": sys.version.split()[0], "sqlite": sqlite3.sqlite_version, "chromadb": version("chromadb"),
        "ollama": service.request("/version", timeout=5)["version"], "models": models,
        "embedding_version": embedding_version, "dimension": len(vector), "generation_model": OLLAMA_MODEL,
        "retrieval": {"vector_minimum": MIN_SIMILARITY, "relative_window": RELATIVE_WINDOW,
                      "semantic_top_k": SEMANTIC_TOP_K, "lexical_fusion_limit": LEXICAL_FUSION_LIMIT,
                      "keyword_weight": KEYWORD_WEIGHT, "semantic_weight": SEMANTIC_WEIGHT, "rrf_k": RRF_CONSTANT},
        "cache": {"policy": POLICY, "semantic_ttl_seconds": TTL}, "inspector": True,
        "fixture_hashes": {path.name: file_hash(path) for path in
                           [*sorted((HERE.parent / "baseline/fixtures").glob("*.md")), fixture_path("phong-may.md")]},
    }


def wait_ready(client, timeout=120):
    start = monotonic()
    while True:
        search = api(client, "/api/search/status")
        documents = api(client, "/api/developer/documents")["items"]
        items = {item["id"]: item for item in api(client, "/api/memory")}
        active = [items.get(document["memory_id"], {}) for document in documents]
        if (search["mode"] == "hybrid" and search["indexed_chunks"] == search["total_chunks"]
                and active and all(item.get("metadata") is not None and item.get("index_status") == "ready"
                                   for item in active)):
            return {"seconds": round(monotonic() - start, 4), "search": search, "documents": documents,
                    "memory": [{key: item.get(key) for key in ("id", "index_status", "indexed_chunks",
                                                                "total_chunks", "metadata")} for item in active]}
        if monotonic() - start >= timeout:
            raise RuntimeError(f"Index readiness timed out: {search}; active memory: {active}")
        sleep(0.2)


@contextmanager
def isolated_client():
    import os

    directory = ROOT / (".chatbox-e2e-" + uuid4().hex)
    directory.mkdir()
    try:
        with patch.dict(os.environ, {"CHATBOX_DATA_DIR": str(directory), "CHATBOX_SECURE_COOKIE": "1",
                                     "CHATBOX_DEVELOPER_INSPECTOR": "1"}), client_for(app) as client:
            account(client, "e2e-" + uuid4().hex[:12], uuid4().hex)
            yield client
    finally:
        if directory.resolve().parent != ROOT.resolve():
            raise RuntimeError("Unexpected scratch directory")
        shutil.rmtree(directory)


def capture_turn(client, cid, question, mode, document_id):
    stamp = now()
    start = perf_counter()
    try:
        actual = turn(client, cid, question, mode, document_id)
    except Exception as error:
        actual = {"http": 0, "seconds": round(perf_counter() - start, 6), "response": {},
                  "runtime_error": f"{type(error).__name__}: {error}"}
    trace = None
    if actual["http"] == 200:
        try:
            trace = latest(client, cid)
        except Exception as error:
            actual["trace_error"] = f"{type(error).__name__}: {error}"
    return {**actual, "timestamp": stamp, "conversation_id": cid, "selected_document_id": document_id,
            "trace": trace}


def execute(client, cases, references, run, stage_name, repetition, output):
    docs = {path.name: upload(client, path.name) for path in sorted((HERE.parent / "baseline/fixtures").glob("*.md"))
            if not path.name.startswith("hoc-bong")}
    demo = fixture_path("phong-may.md")
    docs[demo.name] = upload(client, demo.name, demo.read_bytes())
    readiness = wait_ready(client)
    overview = api(client, "/api/developer/overview")
    session = {"name": stage_name, "repetition": repetition, "initial_index": readiness, "overview": overview,
               "build": api(client, "/api/version"), "initial_rules": api(client, "/api/rules"), "stages": []}
    run["sessions"].append(session)
    demo_cid = conversation(client, "Demo") if stage_name == "official" else None
    version_state = {}
    for case in cases:
        ref = references[case["id"]]
        stage = case.get("stage")
        alarms = []
        if stage:
            document_id = version_fixture(client, stage, version_state)
            readiness = wait_ready(client)
            session["stages"].append({"stage": stage, "selected_id": document_id,
                                      "operation": version_state.get(stage), "readiness": readiness})
            contract = ref["document_contract"]
            if document_id is not None:
                published = next((doc for doc in readiness["documents"] if doc["id"] == document_id), {})
                expected_hash = run["environment"]["fixture_hashes"][contract["content_file"]]
                if (published.get("revision"), published.get("content_sha256"), published.get("filename")) != (
                        contract["revision"], expected_hash, contract["published_filename"]):
                    alarms.append({"kind": "fixture_revision_mismatch", "actual": published, "contract": contract})
        else:
            document_id = docs[case["fixture"]]["id"] if case.get("attach", True) else None
        if stage_name == "stability" and case["id"] not in run["priority"]:
            continue
        cid = demo_cid if case["group"] == "demo" else conversation(client, case["id"])
        prior = capture_turn(client, cid, case["prior"], "grounded", document_id) if case.get("prior") else None
        actual = capture_turn(client, cid, case["question"], case["mode"], document_id)
        row = {"case_id": case["id"], "question": case["question"], "group": case["group"],
               "mode": case["mode"], "repetition": repetition, "stage": stage,
               "documents": readiness["documents"], "index_generation": readiness["search"]["generation"],
               "setup_alarms": alarms, "actual": actual, "prior": prior}
        run[stage_name].append(row)
        write_json(output, run)
        print(stage_name, repetition, case["id"], actual["http"], actual["seconds"], flush=True)


def capture(command, output, repetitions):
    cases, references, priority = inputs()
    if command == "capture":
        if output.exists() and read_json(output)["official"]:
            raise ValueError("Use a fresh path for the official response capture")
        run = {"run_id": uuid4().hex, "started_at": now(), "environment": environment(), "priority": priority,
               "official": [], "stability": [], "sessions": []}
        write_json(output, run)
        try:
            with isolated_client() as client:
                execute(client, cases, references, run, "official", 0, output)
        except Exception as error:
            run["capture_error"] = f"{type(error).__name__}: {error}"
            write_json(output, run)
            raise
        run["official_completed_at"] = now()
    else:
        run = read_json(output)
        if run["environment"] != environment() or len(run["official"]) != 71:
            raise ValueError("Stability requires the complete official run and matching runtime")
        if run["stability"]:
            raise ValueError("Stability is already recorded in this artifact")
        selected = [case for case in cases if case["id"] in priority or case.get("stage")]
        for repetition in range(1, repetitions + 1):
            with isolated_client() as client:
                execute(client, selected, references, run, "stability", repetition, output)
        run["stability_completed_at"] = now()
    write_json(output, run)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("validate", "capture", "stability", "score", "review"))
    parser.add_argument("--result", type=Path, default=HERE / "review/e2e_results.json")
    parser.add_argument("--review", type=Path, default=HERE / "review/e2e_review_sample.json")
    parser.add_argument("--repetitions", type=int, default=5)
    args = parser.parse_args()
    if args.command == "validate":
        cases, refs, _ = inputs()
        print(json.dumps({"cases": len(cases), "needs_review": sum(r["review_status"] == "NEEDS_REVIEW"
                                                                  for r in refs.values()),
                          "sidecar_sha256": file_hash(SIDECAR)}))
    elif args.command in {"capture", "stability"}:
        args.result.parent.mkdir(parents=True, exist_ok=True)
        capture(args.command, args.result, args.repetitions)
    else:
        from e2e_scoring import score_file, review_file
        (score_file(args.result) if args.command == "score" else review_file(args.result, args.review))


if __name__ == "__main__":
    main()
