"""Exercise Phase 09B evidence diagnostics against local Ollama in scratch workspaces."""

import argparse
import json
import math
from pathlib import Path
from uuid import uuid4

from phase02_support import account, client_for, isolated_data
from run_baseline import app, await_index, conversation, turn, upload
from verify_inspector import latest
from app.services.developer_debug import EVIDENCE_LIMIT, evidence, trace
from app.services.document_service import normalize_excerpt


DOCUMENTS = {
    "A.md": """Máy chủ NV-731 có RAM 128 GB.
Máy chủ NV-731 có CPU 16 nhân.
Máy chủ NV-732 có CPU 32 nhân.
Máy chủ NV-731 được bảo hành 36 tháng.""",
    "B.md": """Máy chủ NV-731 có RAM 128 GB.
Máy chủ NV-731 có CPU 24 nhân.
Máy chủ NV-733 có CPU 48 nhân.
Máy chủ NV-731 có ổ cứng 2 TB.""",
}
QUESTIONS = (
    "Máy chủ NV-731 có bao nhiêu RAM?",
    "Máy chủ NV-731 có bao nhiêu nhân CPU?",
    "Máy chủ NV-732 có bao nhiêu nhân CPU?",
    "Máy chủ NV-731 có bao nhiêu RAM và dung lượng ổ cứng?",
    "Máy chủ NV-731 được bảo hành bao lâu?",
    "Máy chủ NV-731 có card đồ họa gì?",
    "Bộ nhớ của máy chủ NV-731 có dung lượng bao nhiêu?",
    "Máy chủ NV-731 có thông số kỹ thuật như thế nào?",
)


def inspect_turn(client, cid, question):
    response = turn(client, cid, question)
    assert response["http"] == 200, response
    debug = latest(client, cid)["debug"]
    records = debug["evidence_trace"]["records"]
    sent = {}
    excerpts = {}
    for record in records:
        candidates = record.get("candidates", [])
        for candidate in candidates:
            if candidate.get("chunk_id") is not None and candidate.get("excerpt") is not None:
                excerpts[candidate["chunk_id"]] = candidate["excerpt"]
        if record["stage"] == "fusion":
            for candidate in candidates:
                if candidate["fusion_status"] == "scored":
                    assert math.isclose(candidate["rrf"], sum(candidate.get(key, 0) for key in (
                        "keyword_contribution", "semantic_contribution", "metadata_boost",
                    )), abs_tol=1e-14)
                else:
                    assert "rrf" not in candidate
        if record["stage"] == "vector_query":
            assert all(math.isclose(candidate["similarity"], 1 - candidate["distance"]) for candidate in candidates)
        if record["stage"] in {"verification", "qwen_proposal", "verified"}:
            assert record["verification_id"] and record["retrieval_id"] and record["requirement_id"]
        if record["stage"] == "verification":
            attempt = record["attempt"]
            sent[record["verification_id"]] = candidates
            assert [c["source_index"] for c in candidates] == list(range(1, len(candidates) + 1))
            assert record["with_context"] == (attempt in {"initial", "source_group"})
            assert record["partial"] == (attempt == "source_group")
            if attempt == "semantic_fallback":
                assert len(candidates) == 1
        if record["stage"] == "qwen_proposal":
            sources = sent[record["verification_id"]]
            for candidate in candidates:
                index = candidate["source_index"]
                if 1 <= index <= len(sources):
                    assert candidate["chunk_id"] == sources[index - 1]["chunk_id"]
        if record["stage"] == "verified" and not debug["evidence_trace"]["truncated"]:
            for candidate in candidates:
                excerpt = candidate.get("excerpt") or excerpts.get(candidate.get("excerpt_ref"))
                if excerpt and candidate["quote"]:
                    assert all(normalize_excerpt(quote) in normalize_excerpt(excerpt)
                               for quote in candidate["quote"].split("\n\n"))
    final = next(record["candidates"] for record in records if record["stage"] == "final_citations")
    assert [row["chunk_id"] for row in final] == [row["chunk_id"] for row in response["response"]["sources"]]
    return {"actual": response, "debug": debug, "bytes": len(json.dumps(
        debug, ensure_ascii=False, separators=(",", ":")).encode())}


def main(output):
    results = {}
    for order in (("A.md", "B.md"), ("B.md", "A.md")):
        label = "".join(name[0] for name in order)
        with isolated_data(CHATBOX_DEVELOPER_INSPECTOR="1"), client_for(app) as client:
            account(client, "phase09b2", uuid4().hex)
            docs = [upload(client, name, DOCUMENTS[name].encode()) for name in order]
            await_index(client, timeout=120)
            outcomes = results[label] = []
            for number, question in enumerate(QUESTIONS, 1):
                cid = conversation(client, question)
                outcomes.append(inspect_turn(client, cid, question))
                print(label, number, outcomes[-1]["bytes"], flush=True)
                if number == 1:
                    repeat = inspect_turn(client, cid, question)
                    cache = repeat["debug"]["evidence_trace"]["cache"]["kind"]
                    stages = [r["stage"] for r in repeat["debug"]["evidence_trace"]["records"]]
                    if cache:
                        assert "retrieval" not in stages and "verification" not in stages
                    results[label + "_repeat"] = {"cache": cache, "stages": stages}
            if label == "BA":
                for index in range(3):
                    content = "\n\n".join(
                        f"## Khu {index}-{section}\nTrạm Bạch Hạc có RAM {64 + section} GB. "
                        + "Máy chủ Trạm Bạch Hạc vận hành tại trung tâm dữ liệu. " * 36 for section in range(4)
                    )
                    upload(client, f"long-{index}.md", content.encode())
                await_index(client, timeout=120)
                cid = conversation(client, "Multi-chunk candidates")
                results["multi"] = inspect_turn(client, cid, "Trạm Bạch Hạc có bao nhiêu RAM?")
                records = results["multi"]["debug"]["evidence_trace"]["records"]
                assert any(candidate["reason"] == "shortlist_limit" for record in records
                           if record["stage"] == "shortlist_decision" for candidate in record["candidates"])
                trace_id = latest(client, cid)["id"]
                with client_for(app) as other:
                    account(other, "trace-other", uuid4().hex)
                    paths = [f"/api/developer/turns/{trace_id}", f"/api/developer/documents/{docs[0]['id']}",
                             f"/api/developer/chunks/{docs[0]['id']}"]
                    results["isolation"] = [other.get(path).status_code for path in paths]
                    assert results["isolation"] == [404, 404, 404]
            output.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf8")

    state = {"evidence_trace": {"records": [], "truncated": False}, "_evidence_ids": {}, "_evidence_bytes": 0}
    token = trace.set(state)
    try:
        for index in range(200):
            evidence("probe", text="password=AuditSecret " + str(index) + "x" * 900)
    finally:
        trace.reset(token)
    assert state["evidence_trace"]["truncated"] and state["_evidence_bytes"] <= EVIDENCE_LIMIT
    assert "AuditSecret" not in json.dumps(state)
    results["limits"] = {"truncated": True, "bytes": state["_evidence_bytes"], "redacted": True}
    output.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    main(parser.parse_args().output)
