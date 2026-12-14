"""Live citation metadata and canonical document contract checks."""

import argparse
from hashlib import sha256
from pathlib import Path
import re

from run_e2e import api, capture_turn, isolated_client, wait_ready, write_json
from run_baseline import conversation, fixture, upload, version_fixture


def metadata(output):
    rows = []
    variants = [
        ("neutral", "học phí", "Cho biết học phí và số lượng học viên của Mộc Lan.", "Mộc Lan.md",
         "Chỉ tiêu Mộc Lan là 30 học viên. Học phí Mộc Lan là 240 nghìn đồng.", "30 học viên", "240 nghìn", True),
        ("disclosure", "học phí", "Cho biết học phí và số lượng học viên của Mộc Lan.", "hoc_phi-241-nghin.md",
         "Chỉ tiêu Mộc Lan là 31 học viên. Học phí Mộc Lan là 241 nghìn đồng.", "31 học viên", "241 nghìn", False),
        ("original_fee_fixture", "phí nội bộ", "Quỹ Lụa thu phí quốc tế và phí nội bộ bao nhiêu?", "bang-phi-thu.md",
         "Phí nội bộ của Quỹ Lụa là 4 nghìn đồng.\n"
         "Phí quốc tế của Quỹ Lụa là 26 nghìn đồng.\n"
         "Phí duy trì của Quỹ Lụa là 9 nghìn đồng.\n"
         "Phí quốc tế của Quỹ Tràm là 70 nghìn đồng.", "26 nghìn", "4 nghìn", True),
    ]
    for label, topic, question, filename, content, wanted, forbidden, allowed in variants:
        with isolated_client() as client:
            document = upload(client, filename, content.encode())
            wait_ready(client)
            for repeat in range(1, 6):
                cid = conversation(client, label)
                response = client.post("/api/rules", json={"original": f"Chặn chủ đề {topic}",
                                       "kind": "block_topic", "value": topic, "conversation_id": cid})
                response.raise_for_status()
                actual = capture_turn(client, cid, question, "grounded", document["id"])
                reply = actual["response"]
                stored = api(client, f"/api/conversations/{cid}")["messages"]
                assistant = [message for message in stored if message["role"] == "assistant"]
                sources = reply.get("sources", [])
                public = f"{reply} {assistant}".casefold()
                secret_number = re.search(r"\d+", forbidden)[0]
                clean = forbidden not in public and not (
                    not allowed and document["filename"].casefold() in public
                ) and not re.search(rf"(?<!\w){secret_number}[-_ ]+nghin", public)
                provenance = bool(sources) and all(
                    source["document_id"] == document["id"] and source["document_revision"] == 1
                    and source["filename"] == document["filename"] and wanted in source["quote"]
                    and forbidden not in source["excerpt"]
                    for source in sources
                )
                passed = actual["http"] == 200 and clean and (
                    wanted in reply["answer"] and provenance and reply["answer_origin"] == "mixed"
                    if allowed else not sources and reply["answer_origin"] == "system"
                )
                rows.append({"group": label, "repeat": repeat, "passed": passed, "actual": actual,
                             "clean": clean, "provenance": provenance, "stored_assistant": assistant})
                write_json(output, {"metadata": rows})
                print(label, repeat, passed, flush=True)
    return all(row["passed"] for row in rows)


def versioning(output):
    documents = {}
    hashes = {name: sha256(fixture(name)).hexdigest() for name in ("hoc-bong-v1.md", "hoc-bong-v2.md")}
    question = "Mã học bổng Sao Bắc hiện hành là gì?"
    with isolated_client() as client:
        def query(text, selected=None):
            cid = conversation(client, "canonical")
            return capture_turn(client, cid, text, "auto" if selected else "grounded", selected)

        for stage in ("v1", "duplicate", "same_name", "different_name"):
            selected = version_fixture(client, stage, documents)
            wait_ready(client)
        before = api(client, "/api/developer/documents")["items"]
        selected = documents["different_name"]["id"]
        canonical = query("Mã học bổng Sao Bắc theo phiên bản 2 là gì?", selected)
        conflict = query(question)
        version_fixture(client, "replace", documents)
        ready = wait_ready(client)
        current = query(question)
    selected_document = next(doc for doc in before if doc["id"] == selected)
    published = canonical["response"]
    selected_sources = published.get("sources", [])
    canonical_pass = (
        canonical["http"] == 200 and documents["different_name"]["operation"] == "duplicate"
        and selected == documents["same_name"]["id"] and selected != documents["v1"]["id"]
        and selected_document["content_sha256"] == hashes["hoc-bong-v2.md"]
        and selected_document["revision"] == 1 and "SB-926" in published["answer"]
        and "SB-142" not in published["answer"] and not published["cache_kind"]
        and bool(selected_sources) and all(
            source["document_id"] == selected and source["document_revision"] == selected_document["revision"]
            and source["processing_key"] == selected_document["processing_key"]
            and source["filename"] == selected_document["filename"] and "SB-926" in source["quote"]
            for source in selected_sources)
    )
    current_body = current["response"]
    current_sources = current_body.get("sources", [])
    active = {item["id"]: item for item in ready["documents"]}
    current_pass = (
        current["http"] == 200 and len(active) == 2
        and active[documents["v1"]["id"]]["revision"] == 2
        and all(item["content_sha256"] == hashes["hoc-bong-v2.md"] for item in active.values())
        and "SB-926" in current_body["answer"] and "SB-142" not in current_body["answer"]
        and bool(current_sources) and all(
            item["document_id"] in active and item["document_revision"] == active[item["document_id"]]["revision"]
            and "SB-926" in item["quote"] for item in current_sources)
    )
    conflict_body = conflict["response"]
    conflict_pass = conflict["http"] == 200 and (
        conflict_body.get("answer_origin") == "insufficient" and not conflict_body["sources"]
        or "SB-142" in conflict_body["answer"] and "SB-926" in conflict_body["answer"]
        and len({item["document_id"] for item in conflict_body["sources"]}) == 2
        and "mâu thuẫn" in conflict_body["answer"].casefold()
    )
    result = {"canonical_048": canonical_pass, "current_050": current_pass, "conflicting_active": conflict_pass,
              "selected": canonical, "current": current, "conflict": conflict,
              "before": before, "active": list(active.values()), "uploads": documents, "hashes": hashes}
    write_json(output, result)
    print("canonical", canonical_pass, "current", current_pass, "conflict", conflict_pass)
    return canonical_pass and current_pass and conflict_pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", choices=("metadata", "versioning"))
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    raise SystemExit(0 if {"metadata": metadata, "versioning": versioning}[args.suite](args.output) else 1)
