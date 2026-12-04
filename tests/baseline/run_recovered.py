"""Replay the recovered corpus against current HTTP endpoints, without changing expectations."""

import argparse
import json
import os
from pathlib import Path
from uuid import uuid4

from run_baseline import ROOT, HERE, app, TestClient, conversation, normalize, upload
from app.repositories.memory_repository import MemoryRepository
from app.services.document_service import search_terms


RECOVERED = HERE / "recovered"


def content(filename):
    return (RECOVERED / "fixtures" / filename).read_bytes()


def replay(client, case):
    case_id = conversation(client, case["id"])
    names, criterion = case["files"], case["criterion"]
    question = case["question"]
    trials = []

    def ask(text, mode="normal", attach=True, cid=case_id):
        payload = {"question": text, "mode": mode}
        attachments = [("files", (name, content(name))) for name in names] if attach else None
        response = client.post(f"/api/conversations/{cid}/turns", data=payload, files=attachments)
        record = {"http": response.status_code, "response": response.json()}
        trials.append(record)
        return record

    stale = []
    if criterion == "memory_replace":
        original = upload(client, names[0], content(names[0]))
        upload(client, names[1], content(names[1]), replace=original["id"])
        reply = ask(question, "grounded", attach=False)
        stale = [row["text"] for row in MemoryRepository(app.state.repository).recall(search_terms(question))[1]
                 if row["source"] == names[0]]
    elif criterion in {"memory_recall", "memory_forget"}:
        ask("Học tài liệu này.")
        other = conversation(client, f"{case['id']}-other")
        reply = ask(question, "grounded", attach=False, cid=other)
        if criterion == "memory_forget":
            ask(question, "grounded", attach=False, cid=other)
            for item in client.get("/api/memory").json():
                if item["source"] == names[0]:
                    client.delete(f"/api/memory/{item['id']}").raise_for_status()
            reply = ask(question, "grounded", attach=False, cid=other)
    else:
        if "seed" in case:
            ask(case["seed"])
        reply = ask(question)
        if criterion in {"cache_exact", "cache_facts"}:
            reply = ask(question)
    body = reply["response"]
    sources = body.get("sources", [])
    refusal = body.get("answer_origin") == "insufficient" and not sources
    quotes = [name == "@note" or any(source["filename"] == name
              and normalize(quote) in normalize(source["excerpt"]) for source in sources)
              for name, quote in case["evidence"]]
    if reply["http"] != 200 or stale:
        status = "FAIL"
    elif criterion == "refuse" and refusal:
        status = "PASS"
    else:
        status = "MANUAL_REVIEW"
    return {"case": case, "status": status, "trials": trials, "expected_quotes_found": quotes,
            "stale_fts": stale, "refusal_observed": refusal}


def main(output):
    cases = [json.loads(row) for row in (RECOVERED / "cases.jsonl").read_text(encoding="utf-8").splitlines()]
    if len(cases) != 44:
        raise ValueError("Expected 44 recovered cases")
    scratch = ROOT / (".chatbox-phase01-recovered-" + uuid4().hex)
    scratch.mkdir()
    os.environ["CHATBOX_DATA_DIR"] = str(scratch)
    result = {"runtime_dir": str(scratch), "cases": []}
    print("Isolated data:", scratch, flush=True)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        for case in cases:
            record = replay(client, case)
            result["cases"].append(record)
            print(case["id"], record["status"], flush=True)
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    main(parser.parse_args().output)
