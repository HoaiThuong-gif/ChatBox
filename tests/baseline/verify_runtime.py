"""Run model, document, indexing, cache and rule probes on disposable data."""

import argparse
from io import BytesIO
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
from time import perf_counter, sleep
from unittest.mock import patch
from uuid import uuid4

from run_baseline import (ROOT, app, TestClient, await_index, conversation, fixture, index_counts,
                          retrieval_trial, turn, upload)
from app.repositories.memory_repository import MemoryRepository
from app.repositories.semantic_cache_repository import SemanticCacheRepository, TTL
from app.repositories.rule_repository import RuleRepository
from app.services import ollama_service
from app.services.document_chunks import split_document
from app.services.document_service import process_document, search_terms
from app.services.semantic_cache import canonical
from app.services.semantic_search import EmbeddingError, OllamaEmbedding, fuse
from app.services.word_reader import find_libreoffice
from docx import Document
import pymupdf


CLIENT = {"base_url": "http://localhost", "client": ("127.0.0.1", 50000)}


def embedding_probe():
    service = OllamaEmbedding("bge-m3")
    phrases = ["Phòng máy có bao nhiêu máy tính?", "Phòng máy có bao nhiêu máy tính?",
               "Có mấy máy tính trong phòng máy?", "Bánh mì nướng cần bao nhiêu bột?"]
    result = {"input": phrases, "requests": []}
    try:
        result["version"] = service.version()
        for _ in range(2):
            start = perf_counter()
            reply = service.request("/embed", {"model": service.model, "input": phrases}, timeout=45)
            vectors = reply["embeddings"]
            result["requests"].append({
                "seconds": perf_counter() - start, "load_ns": reply.get("load_duration"),
                "total_ns": reply.get("total_duration"), "dimension": [len(vector) for vector in vectors],
                "finite": all(math.isfinite(x) for vector in vectors for x in vector),
                "cosine_vs_first": [
                    sum(a * b for a, b in zip(vectors[0], other, strict=True))
                    / (math.hypot(*vectors[0]) * math.hypot(*other)) for other in vectors
                ],
            })
    except EmbeddingError as error:
        result["blocked"] = str(error)
    return result


def document_probes():
    word = Document()
    word.add_heading("Thông báo thử", level=1)
    word.add_paragraph("Kho Vân có 37 máy.", style="List Bullet")
    table = word.add_table(rows=2, cols=2)
    for row, values in zip(table.rows, (("Kho", "Số máy"), ("Vân", "37")), strict=True):
        for cell, value in zip(row.cells, values, strict=True):
            cell.text = value
    word_bytes = BytesIO()
    word.save(word_bytes)
    font = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/arial.ttf"
    output = {}
    markdown = "# Mức GPA\n## Cấp Trường\n- Điểm trung bình phải đạt từ\n3,20/4.\n\n## Cấp Khoa\n- Điểm trung bình đạt từ 3,00/4."
    samples = {"layout.md": (markdown.encode(), ["3,20/4", "3,00/4"], None),
               "fixture.docx": (word_bytes.getvalue(), ["Kho Vân có 37 máy.", "Vân | 37"], None)}
    with pymupdf.open() as original:
        page = original.new_page()
        vietnamese = "Thông báo: Kho Vân có 37 máy tính."
        page.insert_text((55, 70), vietnamese, fontname="VNArial", fontfile=str(font), fontsize=17)
        samples["vietnamese.pdf"] = (original.tobytes(), [vietnamese], None)
        with pymupdf.open() as raster:
            raster_page = raster.new_page()
            raster_page.insert_image(raster_page.rect, pixmap=page.get_pixmap(dpi=180))
            if raster_page.get_text().strip():
                raise ValueError("Scan fixture must contain no text layer")
            samples["scan.pdf"] = (raster.tobytes(), [vietnamese], None)
    with pymupdf.open() as grid:
        page = grid.new_page()
        for x in (45, 160, 270):
            page.draw_line((x, 50), (x, 125))
        for y in (50, 75, 100, 125):
            page.draw_line((45, y), (270, y))
        for y, label, value in ((66, "Site", "Count"), (91, "East", "37"), (116, "West", "52")):
            page.insert_text((55, y), label)
            page.insert_text((170, y), value)
        samples["table.pdf"] = (grid.tobytes(), ["East | 37", "West | 52"], None)
    with pymupdf.open() as columns:
        page = columns.new_page()
        for x, y, text in ((45, 55, "Left heading"), (45, 80, "Left paragraph 37."),
                           (310, 55, "Right heading"), (310, 80, "Right paragraph 52.")):
            page.insert_text((x, y), text)
        samples["columns.pdf"] = (columns.tobytes(), ["Left paragraph 37.", "Right paragraph 52."],
                                  ["Left heading", "Left paragraph", "Right heading", "Right paragraph"])
    tesseract = next((str(path) for path in (
        Path(os.environ.get("TESSERACT_PATH", "tesseract.exe")),
        Path(shutil.which("tesseract") or "tesseract.exe"),
        ROOT / ".venv/ocr/tesseract.exe",
        Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Tesseract-OCR/tesseract.exe",
    ) if path.is_file()), None)
    libreoffice = find_libreoffice()
    output["tools"] = {"tesseract": tesseract, "libreoffice": str(libreoffice) if libreoffice else None}
    if tesseract:
        output["tools"]["tesseract_version"] = command(tesseract, "--version")
        output["tools"]["tesseract_languages"] = command(tesseract, "--list-langs")
    if libreoffice:
        output["tools"]["libreoffice_version"] = command(str(libreoffice), "--version")
        docx = Path(os.environ["CHATBOX_DATA_DIR"]) / "legacy.docx"
        docx.write_bytes(word_bytes.getvalue())
        profile = (docx.parent / "lo-profile").as_uri()
        output["tools"]["legacy_conversion"] = command(str(libreoffice), "-env:UserInstallation=" + profile,
                                                        "--headless", "--convert-to", "doc:MS Word 97",
                                                        "--outdir", str(docx.parent), str(docx))
        legacy = docx.with_suffix(".doc")
        if legacy.is_file():
            samples["legacy.doc"] = (legacy.read_bytes(), ["Kho Vân có 37 máy."], None)
    if "legacy.doc" not in samples:
        output["legacy.doc"] = {"status": "BLOCKED", "reason": "No genuine DOC fixture/converter"}
    for name, (payload, expected, order) in samples.items():
        start = perf_counter()
        result = process_document(name, payload)
        elapsed = perf_counter() - start
        start = perf_counter()
        chunks = split_document(result.pages or [result.text], result.report)
        facts_match = all(expected_fact in result.text for expected_fact in expected)
        if order is not None:
            offsets = [result.text.find(item) for item in order]
            facts_match &= min(offsets) >= 0 and offsets == sorted(offsets)
        if name == "layout.md":
            facts_match &= any("từ 3,20/4" in chunk.text and "Cấp Trường" in chunk.context for chunk in chunks)
            facts_match &= any("3,00/4" in chunk.text and "Cấp Khoa" in chunk.context for chunk in chunks)
        output[name] = {
            "status": "BLOCKED" if name == "scan.pdf" and not tesseract else "PASS" if facts_match else "FAIL",
            "expected": expected, "order": order, "text": result.text, "report": result.report,
            "extract_and_chunk_seconds": elapsed, "chunk_only_seconds": perf_counter() - start,
            "chunks": [vars(chunk) for chunk in chunks],
        }
    return output


def command(*args):
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=65, errors="replace")
        return {"exit": result.returncode, "stdout": result.stdout.strip(), "stderr": result.stderr.strip()}
    except (OSError, subprocess.TimeoutExpired) as error:
        return {"error": str(error)}


def wait_index(client, seconds=20):
    start = perf_counter()
    status = await_index(client, seconds)
    return {"status": status, "seconds": perf_counter() - start, "counts": index_counts()}


def cache_probes(client, document):
    results = {}
    cid = conversation(client, "Cache")
    question = "Phòng máy A305 ở tầng mấy?"
    equivalent = "Phòng máy A305 ở tầng bao nhiêu?"
    calls = []
    original = ollama_service.urlopen

    def count_call(request, *args, **kwargs):
        calls.append(request.full_url)
        return original(request, *args, **kwargs)

    def record(label, text=question, conv=cid, selection=None):
        calls.clear()
        result = turn(client, conv, text, document_id=selection)
        result["ollama_chat_requests"] = len(calls)
        results[label] = result

    with patch.object(ollama_service, "urlopen", side_effect=count_call):
        record("first")
        record("exact_repeat")
        record("canonical_paraphrase", equivalent)
        for label, text in {
            "entity": "Phòng máy B202 ở tầng mấy?", "number": "Phòng máy A305 có 32 máy tính không?",
            "unit": "Phòng máy A305 có bao nhiêu GB?", "condition": "Ngày lễ phòng máy A305 ở tầng mấy?",
            "negation": "Phòng máy A305 không ở tầng mấy?",
        }.items():
            record(label, text)
        record("document_scope", selection=document["id"])
        record("other_conversation", conv=conversation(client, "Other Cache"))
        with app.state.repository.connect(write=True) as db:
            row = db.execute("SELECT id,partition FROM semantic_answer_cache "
                             "WHERE conversation_id=? AND canonical_question=?",
                             (cid, canonical(question))).fetchone()
            if row:
                db.execute("UPDATE semantic_answer_cache SET created_at=unixepoch()-? WHERE id=?", (TTL + 1, row[0]))
        results["ttl_entry_live_after_age"] = (SemanticCacheRepository(app.state.repository)
                                               .get(row[1], row[0], canonical(question)) is not None
                                               if row else None)
        record("after_semantic_ttl", equivalent)
        memory = MemoryRepository(app.state.repository)
        revision = memory.current_revision()
        upload(client, "cache-revision.md", b"# Synthetic revision\nThe notebook color is amber.")
        wait_index(client)
        record("memory_revision")
        results["memory_revision"]["revisions"] = [revision, memory.current_revision()]
        rule_revision = RuleRepository(app.state.repository).snapshot(cid)[0]
        rule = client.post("/api/rules", json={"original": "Trả lời ngắn gọn", "kind": "style",
                                                "value": "short", "conversation_id": cid})
        rule.raise_for_status()
        record("rule_revision")
        results["rule_revision"]["revisions"] = [
            rule_revision, RuleRepository(app.state.repository).snapshot(cid)[0],
        ]
        client.delete(f"/api/memory/{document['memory_id']}").raise_for_status()
        record("source_deleted")
    return results


def rules_probes(client):
    cid = conversation(client, "Rules")
    other = conversation(client, "Other Rules")
    payload = {"original": "Chặn chủ đề thiên văn", "kind": "block_topic",
               "value": "thiên văn", "conversation_id": cid}
    response = client.post("/api/rules", json=payload)
    response.raise_for_status()
    rule = response.json()
    question = "Thiên văn là gì?"
    results = {"created": rule, "scoped": turn(client, cid, question, "normal"),
               "other": turn(client, other, question, "normal")}
    response = client.put(f"/api/rules/{rule['id']}", json=dict(payload, active=False, version=rule["version"]))
    response.raise_for_status()
    results["disabled"] = turn(client, cid, question, "normal")
    results["deleted_http"] = client.delete(f"/api/rules/{rule['id']}").status_code
    style = client.post("/api/rules", json={"original": "Trả lời bằng danh sách", "kind": "style",
                                            "value": "bullets", "conversation_id": cid})
    style.raise_for_status()
    results["style"] = turn(client, cid, "Phí chuyển khoản quốc tế của quỹ Hạt Dẻ là bao nhiêu?")
    required = client.post("/api/rules", json={"original": "Mọi chủ đề cần nguồn", "kind": "require_sources",
                                               "value": "*"})
    required.raise_for_status()
    results["global_require"] = turn(client, other, question, "normal")
    blocker = client.post("/api/rules", json=dict(payload, conversation_id=None))
    blocker.raise_for_status()
    results["global_conflict"] = turn(client, other, question, "auto")
    results["direct_chat"] = client.post("/api/chat", json={"question": question}).json()
    results["direct_document"] = client.post("/api/documents/chat", data={"question": question},
                                             files={"document": ("tai-chinh.md", fixture("tai-chinh.md"))}).json()
    results["messages"] = client.post(f"/api/conversations/{other}/messages", json={"question": question}).json()
    client.delete(f"/api/rules/{required.json()['id']}").raise_for_status()
    with (patch.object(ollama_service.OllamaService, "generate_reply",
                       return_value="Hoạt động cuối tuần: tìm hiểu thiên văn."),
          patch.object(ollama_service.OllamaService, "structured_reply",
                       return_value='{"decision":"different"}')):
        results["output_rule_branch_with_stub"] = turn(
            client, other, "Gợi ý một hoạt động cuối tuần.", "normal",
        )
    return results


def integrated(client):
    result = {"labels": {}}
    uploads = {}
    expected_domains = {
        "giao-duc.md": ["giáo dục"], "cong-nghe.md": ["công nghệ"],
        "tai-chinh.md": ["tài chính"], "y-te.md": ["y tế"],
        "hanh-chinh.md": ["hành chính"], "da-chu-de.md": ["công nghệ", "tài chính"],
    }
    for name, terms in expected_domains.items():
        start = perf_counter()
        uploads[name] = upload(client, name)
        memory_id = uploads[name]["memory_id"]
        row = client.get(f"/api/memory/{memory_id}").json()
        while not row.get("metadata") and perf_counter() - start < 9:
            sleep(0.3)
            row = client.get(f"/api/memory/{memory_id}").json()
        result["labels"][name] = {"expected_domain_or_topic": terms, "metadata": row.get("metadata"),
                                  "error": row.get("classification_error"), "wait_seconds": perf_counter() - start}
    result["indexed"] = wait_index(client)
    question = "Phí chuyển khoản quốc tế của quỹ Hạt Dẻ là bao nhiêu?"
    result["retrieval"] = retrieval_trial(question, "tai-chinh.md", ["45 nghìn đồng"])
    semantic = app.state.semantic
    if semantic.version:
        terms = search_terms(question)
        lexical = MemoryRepository(app.state.repository).recall(terms)[1]
        neighbors = semantic.repository.neighbors(semantic.version, semantic.embedding.embed([question])[0], 24)
        removed_labels = lambda rows: [dict(row, metadata_json=None) for row in rows]
        result["label_ranking_ablation"] = {
            "with": [(row["chunk_id"], row.get("rrf")) for row in fuse(lexical, neighbors, terms)],
            "without": [(row["chunk_id"], row.get("rrf")) for row in
                        fuse(removed_labels(lexical), removed_labels(neighbors), terms)],
        }
    result["duplicate"] = upload(client, "tai-chinh.md")
    result["original"] = uploads["tai-chinh.md"]
    result["after_duplicate"] = index_counts()
    mid = uploads["cong-nghe.md"]["memory_id"]
    result["reprocess"] = client.post(f"/api/memory/{mid}/reprocess").json()
    result["after_reprocess"] = wait_index(client)
    demo = ROOT / "demo/phong-may.md"
    document = upload(client, demo.name, demo.read_bytes())
    wait_index(client)
    result["cache"] = cache_probes(client, document)
    result["after_forget"] = wait_index(client)
    result["deleted_retrieval"] = retrieval_trial("Phòng máy A305 ở tầng mấy?", demo.name, ["tầng 3"])
    limit = perf_counter() + 12
    result["after_prune"] = index_counts()
    while result["after_prune"].get("vectors", 0) > result["after_prune"]["embedding_links"] and perf_counter() < limit:
        sleep(0.5)
        result["after_prune"] = index_counts()
    result["rules"] = rules_probes(client)
    return result


def main(output):
    data_dir = ROOT / (".chatbox-phase01-runtime-" + uuid4().hex)
    data_dir.mkdir()
    print("Isolated data:", data_dir, flush=True)
    os.environ["CHATBOX_DATA_DIR"] = str(data_dir)
    result = {"runtime_dir": str(data_dir), "embedding": embedding_probe()}
    result["ollama_ps"] = command("ollama", "ps")
    result["gpu"] = command("nvidia-smi", "--query-gpu=memory.total,memory.used", "--format=csv")
    result["documents"] = document_probes()
    print("Documents collected", flush=True)
    with TestClient(app, **CLIENT) as client:
        result["integration"] = integrated(client)
    print("Hybrid, cache and rules collected", flush=True)
    with TestClient(app, **CLIENT) as client:
        result["restart"] = wait_index(client)
    fallback = ROOT / (".chatbox-phase01-fallback-" + uuid4().hex)
    fallback.mkdir()
    result["fallback_dir"] = str(fallback)
    with patch.dict(os.environ, {"CHATBOX_DATA_DIR": str(fallback),
                                 "CHATBOX_EMBEDDING_MODEL": "chatbox-test-absent:latest"}):
        with TestClient(app, **CLIENT) as client:
            upload(client, "tai-chinh.md")
            cid = conversation(client, "Fallback")
            question = "Phí chuyển khoản quốc tế của quỹ Hạt Dẻ là bao nhiêu?"
            result["fallback"] = {"index": wait_index(client), "first": turn(client, cid, question),
                                  "repeat": turn(client, cid, question), "counts": index_counts()}
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("Runtime evidence:", output, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    main(parser.parse_args().output)
