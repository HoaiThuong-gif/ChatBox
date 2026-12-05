"""Replay document fidelity and publication checks against isolated owner storage."""

import argparse
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
from contextlib import contextmanager, closing
import shutil
import subprocess
from uuid import uuid4
from unittest.mock import patch
import unicodedata

from phase02_support import ROOT, account, client_for
from run_baseline import app, await_index, conversation, fixture, turn
import pymupdf
from docx import Document

from app.repositories.memory_repository import MemoryRepository
from app.services.document_service import process_document, search_terms
from app.services.word_reader import find_libreoffice


@contextmanager
def scratch():
    directory = ROOT / (".phase07-test-" + uuid4().hex)
    directory.mkdir()
    try:
        yield str(directory)
    finally:
        shutil.rmtree(directory)


def corpus():
    word = Document()
    word.add_heading("Học bổng Sao Bắc", 1)
    word.add_heading("Điều kiện", 2)
    word.add_paragraph("GPA tối thiểu 3.65/4. Không bắt buộc SB-142.")
    word.add_paragraph("Nộp đơn.", "List Number")
    word.add_paragraph("Giữ bản sao.", "List Bullet")
    table = word.add_table(rows=3, cols=3)
    for row, values in zip(table.rows, (("Máy chủ", "RAM (GB)", "Bảo trì"), ("Tùng", "32", ""), ("Trúc", "64", "21 ngày"))):
        for cell, value in zip(row.cells, values):
            cell.text = value
    word.add_paragraph("Hết bảng. Phí 10.000 ₫.")
    buffer = BytesIO()
    word.save(buffer)

    markdown = """# Học bổng Sao Bắc
## Điều kiện
Điều kiện xét học
bổng là GPA tối
thiểu 3.65 trên
thang điểm 4.

Không bắt buộc SB-142. Phí 10.000 ₫.

- Máy chủ
  - Tùng có 32 GB.

| Máy chủ | RAM | Bảo trì |
|---|---|---|
| Tùng | 32 GB | 14 ngày |
| Trúc | 64 GB | 21 ngày |

```python
if valid:
    print("SB-142 | 32 GB")
```

[Hướng dẫn](https://example.test) dùng `SB-142`.
"""
    font = Path(os.environ["WINDIR"]) / "Fonts" / "bahnschrift.ttf"

    def write(page, x, y, lines):
        for offset, line in enumerate(lines):
            page.insert_text((x, y + 16 * offset), line, fontname="PhaseFont", fontfile=str(font), fontsize=11)

    with pymupdf.open() as pdf:
        write(pdf.new_page(), 60, 80, ["Quy chế học bổng Sao Bắc.", "Điều kiện xét học", "bổng là GPA tối",
                                      "thiểu 3.65 trên", "thang điểm 4.", "Không bắt buộc SB-142."])
        simple = pdf.tobytes()
        write(pdf.new_page(), 60, 80, ["Trang cuối ghi phí 10.000 ₫."])
        password = pdf.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="phase07-fixture")

    with pymupdf.open() as pdf:
        page = pdf.new_page()
        write(page, 55, 80, ["Cột trái mở đầu", "hồ sơ Tùng nhận 32 GB."])
        write(page, 325, 80, ["Cột phải mở đầu", "hồ sơ Trúc nhận 64 GB."])
        columns = pdf.tobytes()

    with pymupdf.open() as pdf:
        write(pdf.new_page(), 60, 80, ["Điều kiện hồ sơ là"])
        write(pdf.new_page(), 60, 80, ["GPA 3.65 trên thang điểm 4."])
        continued = pdf.tobytes()

    with pymupdf.open() as pdf:
        for name, ram, days in (("Tùng", "32", "14"), ("Trúc", "64", "21")):
            page = pdf.new_page()
            for y in (100, 125, 150):
                page.draw_line((50, y), (390, y))
            for x in (50, 160, 260, 390):
                page.draw_line((x, 100), (x, 150))
            for x, header, value in zip((60, 170, 270), ("Máy chủ", "RAM (GB)", "Bảo trì (ngày)"), (name, ram, days)):
                write(page, x, 118, [header, value])
        grid = pdf.tobytes()

    with pymupdf.open() as source, pymupdf.open() as scan:
        page = source.new_page()
        write(page, 55, 80, ["Biên bản quét. Mã SCAN-742. Không bắt buộc.", "English scan. Capacity 48 GB."])
        scan.new_page().insert_image(page.rect, pixmap=page.get_pixmap(dpi=180))
        scan_bytes = scan.tobytes(deflate=True)

    with pymupdf.open(stream=simple) as mixed, pymupdf.open(stream=scan_bytes) as scan:
        mixed.insert_pdf(scan)
        write(mixed[1], 60, 180, ["Mã chưa xác minh PREVIEW-913."])
        write(mixed.new_page(), 60, 80, ["Máy chủ Trúc có 64 GB. Mã ZETA-771."])
        mixed_bytes = mixed.tobytes(deflate=True)

    wrap = "Điều kiện xét học bổng là GPA tối thiểu 3.65 trên thang điểm 4."
    return [
        ("pdf-text", "quy-che.pdf", simple, [wrap, "Không bắt buộc SB-142."], [], [], [1], 201),
        ("pdf-columns", "hai-cot.pdf", columns,
         ["Cột trái mở đầu hồ sơ Tùng nhận 32 GB.", "Cột phải mở đầu hồ sơ Trúc nhận 64 GB."],
         [], ["32 GB. hồ sơ Trúc"], [1], 201),
        ("pdf-continuation", "noi-trang.pdf", continued, ["Điều kiện hồ sơ là GPA 3.65 trên thang điểm 4."],
         [], [], [1], 201),
        ("pdf-table", "bang.pdf", grid, ["Máy chủ | RAM (GB) | Bảo trì (ngày)", "Tùng | 32 | 14",
                                        "Trúc | 64 | 21"], [], ["Tùng | 64"], [1, 2], 201),
        ("pdf-mixed", "ho-so.pdf", mixed_bytes, [wrap, "Máy chủ Trúc có 64 GB. Mã ZETA-771."],
         [], ["SCAN-742", "PREVIEW-913"], [1, 3], 201),
        ("pdf-scan", "ban-quet.pdf", scan_bytes, ["SCAN-742", "48 GB", "Không bắt buộc"], [], [], [1], 201),
        ("docx", "hồ sơ Sao Bắc.docx", buffer.getvalue(),
         ["GPA tối thiểu 3.65/4. Không bắt buộc SB-142.", "Tùng | 32 |", "Trúc | 64 | 21 ngày", "10.000 ₫"],
         ["Học bổng Sao Bắc › Điều kiện"], ["Tùng | 64"], None, 201),
        ("markdown", "quy-che.md", markdown.encode(), [wrap, "Tùng | 32 GB | 14 ngày", "Trúc | 64 GB | 21 ngày",
                                                        'if valid:\n    print("SB-142 | 32 GB")'],
         ["Học bổng Sao Bắc › Điều kiện"], ["Tùng | 64 GB"], None, 201),
        ("existing-markdown", "hoc-bong-v1.md", fixture("hoc-bong-v1.md"), ["SB-142"], [], [], None, 201),
        ("empty", "empty.md", b"", [], [], [], None, 400),
        ("corrupt", "corrupt.docx", b"not a ZIP package", [], [], [], None, 400),
        ("incorrect-extension", "incorrect.pdf", b"# This is Markdown", [], [], [], None, 400),
        ("encrypted", "locked.pdf", password, [], [], [], None, 400),
        ("unsupported", "unsupported.txt", b"Plain text", [], [], [], None, 400),
    ]


def legacy_fixture(fixtures, directory, record):
    executable = find_libreoffice()
    if executable is None:
        record("doc-conversion", {"category": "doc", "fixture": "hồ sơ Sao Bắc.doc",
                                  "execution": "unavailable", "blocker_reason": "LibreOffice executable unavailable"})
        return
    _, _, content, facts, contexts, forbidden, pages, http = next(row for row in fixtures if row[0] == "docx")
    folder = Path(directory)
    original = folder / "hồ sơ Sao Bắc.docx"
    original.write_bytes(content)
    result = subprocess.run([str(executable), f"-env:UserInstallation={(folder / 'fixture-profile').as_uri()}",
                             "--headless", "--convert-to", "doc:MS Word 97", "--outdir", str(folder), str(original)],
                            capture_output=True, timeout=60)
    converted = original.with_suffix(".doc")
    if result.returncode or not converted.is_file():
        record("doc-conversion", {"category": "doc", "fixture": converted.name,
                                  "execution": "real", "checks": {"fixture_conversion": False}})
        return
    fixtures.append(("doc-conversion", converted.name, converted.read_bytes(), facts, contexts, forbidden, pages, http))


def run(record, frozen_fixtures=None):
    fixtures = corpus() if frozen_fixtures is None else frozen_fixtures
    with scratch() as directory:
        if frozen_fixtures is None:
            legacy_fixture(fixtures, directory, record)
        with patch.dict(os.environ, {"CHATBOX_DATA_DIR": directory, "CHATBOX_SECURE_COOKIE": "1",
                                     "CHATBOX_DEVELOPER_INSPECTOR": "1", "TMP": directory, "TEMP": directory}):
            with client_for(app) as client:
                owner = account(client, "phase07-owner", "SyntheticDocumentTest-Phase07")
                work = app.state.accounts.get(owner["id"])
                with closing(client_for(app)) as second:
                    account(second, "phase07-other", "SyntheticDocumentTest-Other")
                    pending = []
                    for case_id, filename, content, facts, contexts, forbidden, pages, http in fixtures:
                        response = client.post("/api/documents", files={"document": (filename, content)})
                        payload = response.json()
                        entry = {"category": case_id.split("-")[0], "fixture": filename,
                                 "fixture_sha256": sha256(content).hexdigest(),
                                 "expected_facts": facts, "forbidden_facts": forbidden,
                                 "expected_structure": {"contexts": contexts, "pages": pages},
                                 "execution": "real", "upload": payload, "upload_http": response.status_code,
                                 "checks": {"upload": response.status_code == http}}
                        if response.status_code == 201:
                            document = process_document(filename, content)
                            detail = client.get(f"/api/developer/documents/{payload['id']}").json()
                            mid = payload["memory_id"]
                            entry.update(actual_extracted_content=document.text, processing_warnings=document.report,
                                         metadata=detail, chunks=[vars(chunk) for chunk in document.chunks])
                            all_text = "\n".join(chunk.text for chunk in document.chunks)
                            normalized = unicodedata.normalize("NFC", all_text)
                            checks = entry["checks"]
                            checks.update(facts=all(fact in normalized for fact in facts),
                                          forbidden=not any(fact in normalized for fact in forbidden),
                                          context=all(any(context == chunk.context for chunk in document.chunks)
                                                      for context in contexts),
                                          pages=sorted({chunk.page for chunk in document.chunks if chunk.page})
                                          == (pages or []),
                                          original=client.get(detail["original_url"]).content == content,
                                          metadata=detail["content_sha256"] == sha256(content).hexdigest()
                                          and detail["revision"] == 1 and detail["extracted_text"] == document.text,
                                          isolation=second.get(f"/api/developer/documents/{payload['id']}").status_code == 404)
                            entry["metrics"] = {"chunk_sizes": [len(chunk.text) for chunk in document.chunks],
                                                "critical_facts_found": sum(fact in normalized for fact in facts)}
                            pending.append((case_id, payload, detail, mid, entry))
                        else:
                            record(case_id, entry)
                    index = await_index(client, timeout=90)
                    for case_id, payload, detail, mid, entry in pending:
                        chunks = client.get("/api/developer/chunks", params={"memory_id": mid}).json()["items"]
                        entry["index"] = index
                        entry["indexed_chunks"] = [
                            client.get(f"/api/developer/chunks/{chunk['id']}").json() for chunk in chunks]
                        entry["checks"]["publication"] = bool(chunks) and all(
                            row["fts_indexed"] and row["vector_present"] for row in entry["indexed_chunks"])
                        memory_url = f"/api/memory/{mid}"
                        memory = client.get(memory_url).json()
                        client.post(f"{memory_url}/snapshot").raise_for_status()
                        snapshot_response = client.get(f"{memory_url}/snapshot")
                        snapshot = snapshot_response.json()
                        entry["snapshot"] = {"http": snapshot_response.status_code, "content": snapshot}
                        entry["checks"]["snapshot"] = (
                            snapshot_response.status_code == 200
                            and snapshot["document"]["sha256"] == detail["content_sha256"]
                            and snapshot["document"]["processing_key"] == detail["processing_key"]
                            and snapshot["content"]["extracted_text"] == detail["extracted_text"]
                            and [chunk["text"] for chunk in snapshot["content"]["chunks"]]
                            == [chunk["text"] for chunk in memory["chunks"]]
                        )
                        if case_id == "pdf-mixed":
                            question = "Máy chủ Trúc trong hồ sơ có bao nhiêu GB?"
                            key = {detail["processing_key"]}
                            _, keyword = MemoryRepository(work.repository).recall(search_terms(question), key)
                            entry["keyword"] = keyword
                            hybrid, hybrid_status = work.semantic.recall(question, search_terms(question), key)
                            entry["hybrid"] = {"status": hybrid_status, "candidates": hybrid}
                            entry["retrieval"] = turn(client, conversation(client, "Phase 07 evidence"), question,
                                                      document_id=payload["id"])
                            reply = entry["retrieval"]["response"]
                            entry["checks"]["retrieval"] = any("ZETA-771" in row["text"] for row in keyword)
                            entry["checks"]["answer"] = "64 GB" in reply.get("answer", "") and bool(reply.get("sources"))
                            entry["checks"]["hybrid"] = hybrid_status["mode"] == "hybrid" and any(
                                "ZETA-771" in row["text"] and row.get("semantic_rank") for row in hybrid)
                            entry["checks"]["trusted_pages"] = (
                                "PREVIEW-913" not in detail["extracted_text"]
                                and all(row["page"] in (1, 3) for row in entry["indexed_chunks"])
                                and all(source["page"] == 3 for source in reply.get("sources", []))
                            )
                            entry["checks"]["warning_visible"] = bool(detail["extraction_warning"]) and (
                                "Trang 2" in (payload.get("extraction_warning") or payload.get("review_reason") or ""))
                        if case_id == "pdf-scan" and any(
                            "Cần Tesseract" in (row.get("warning") or "") for row in entry["processing_warnings"]
                        ):
                            entry["blocker_reason"] = "Tesseract executable unavailable"
                            entry["checks"]["blocked_safely"] = not chunks and bool(payload["review_reason"])
                        record(case_id, entry)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("before", "after"))
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    results = json.loads(args.output.read_text(encoding="utf-8")) if args.output.exists() else {}

    def save(case_id, entry):
        checks = entry.get("checks", {})
        status = "BLOCKED" if entry.get("blocker_reason") and checks.get("blocked_safely", True) else (
            "PASS" if checks and all(checks.values()) else "FAIL")
        entry["status"] = status
        entry["failure_reason"] = [name for name, passed in checks.items() if not passed]
        results.setdefault(case_id, {})[args.phase] = entry
        args.output.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(case_id, status, entry["failure_reason"], flush=True)

    run(save)
