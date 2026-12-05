"""Freeze document bytes once and verify real OCR and DOC runtime end to end."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import tempfile
from time import perf_counter
from types import SimpleNamespace
from unicodedata import normalize
from unittest.mock import patch

import pymupdf
from PIL import Image

from phase02_support import account, client_for
from run_baseline import app, await_index, conversation, turn
from verify_phase07 import corpus, legacy_fixture, run as phase07, scratch
from app.repositories.memory_repository import MemoryRepository
from app.services.document_service import process_document, search_terms
from app.services import word_reader


VI = "Kho Sao Bắc có 37 máy. Mã VN-742. Không bắt buộc."
EN = "Orchid warehouse has 48 servers. Code EN-936. Approval is not required."
BOTH = "Biên bản quét. Mã SCAN-742. Không bắt buộc. English scan. Capacity 48 GB."
TABLE = "Máy chủ RAM (GB) Tùng 32 Trúc 64"
NATIVE = "Kho Sao Bắc có 37 máy. Mã VN-742. Không bắt buộc."


def acceptance_fixtures():
    font = Path(os.environ["WINDIR"]) / "Fonts" / "bahnschrift.ttf"

    def source(page, lines, x=55, y=84):
        for offset, line in enumerate(lines):
            page.insert_text((x, y + 28 * offset), line, fontname="PhaseBFont", fontfile=str(font), fontsize=20)

    def scan(target, lines, dpi=180, rotate=False, table=False):
        with pymupdf.open() as original:
            page = original.new_page(width=780, height=450)
            if table:
                source(page, ["Máy chủ", "Tùng", "Trúc"], x=65)
                source(page, ["RAM (GB)", "32", "64"], x=275)
                for y in (61, 89, 117, 145):
                    page.draw_line((55, y), (440, y))
                for x in (55, 250, 440):
                    page.draw_line((x, 61), (x, 145))
            else:
                source(page, lines)
            bitmap = page.get_pixmap(dpi=dpi).tobytes("png")
            if rotate:
                output = BytesIO()
                Image.open(BytesIO(bitmap)).transpose(Image.Transpose.ROTATE_90).save(output, format="PNG")
                bitmap = output.getvalue()
            width, height = (450, 780) if rotate else (780, 450)
            page = target.new_page(width=width, height=height)
            page.insert_image(page.rect, stream=bitmap)
            return page

    definitions = [
        ("ocr-vie", [VI], [["37 máy", "VN-742", "Không bắt buộc"]], [1]),
        ("ocr-eng", [EN], [["48 servers", "EN-936", "not required"]], [1]),
        ("ocr-bilingual", [BOTH], [["SCAN-742", "48 GB", "Không bắt buộc"]], [1]),
        ("ocr-multipage", [VI, EN], [["VN-742"], ["EN-936"]], [1, 2]),
        ("ocr-native-mixed", [NATIVE, EN], [["VN-742"], ["EN-936"]], [2]),
        ("ocr-rotated", [VI], [["37 máy", "VN-742", "Không bắt buộc"]], [1]),
        ("ocr-low-resolution", [VI], [["37 máy", "VN-742", "Không bắt buộc"]], [1]),
        ("ocr-table", [TABLE], [["Máy chủ", "Tùng", "32", "Trúc", "64"]], [1]),
        ("ocr-partial-unreadable", [NATIVE, "", EN], [["VN-742"], [], ["EN-936"]], [2, 3]),
    ]
    for name, references, facts, ocr_pages in definitions:
        with pymupdf.open() as pdf:
            for number, reference in enumerate(references, 1):
                if number not in ocr_pages:
                    source(pdf.new_page(width=780, height=450), [reference])
                elif name == "ocr-partial-unreadable" and number == 2:
                    page = scan(pdf, [])
                    page.insert_text((60, 100), "PREVIEW-913", render_mode=3)
                elif name == "ocr-table":
                    scan(pdf, [], table=True)
                else:
                    lines = [reference]
                    if reference == BOTH:
                        lines = ["Biên bản quét. Mã SCAN-742. Không bắt buộc.", "English scan. Capacity 48 GB."]
                    scan(pdf, lines, dpi=20 if name == "ocr-low-resolution" else 180, rotate=name == "ocr-rotated")
            yield name, f"{name}.pdf", pdf.tobytes(deflate=True, no_new_id=True), references, facts, ocr_pages


def read_frozen(directory):
    manifest = json.loads((directory / "fixtures.json").read_text(encoding="utf-8"))
    suites = []
    for suite in manifest:
        rows = []
        for row in suite:
            case, filename, digest, *expect = row
            data = (directory / f"{case}.bin").read_bytes()
            if sha256(data).hexdigest() != digest:
                raise ValueError(f"Fixture changed: {case}")
            rows.append((case, filename, data, *expect))
        suites.append(rows)
    return suites


def freeze(directory):
    previous = corpus()
    legacy_fixture(previous, str(directory), lambda case, entry: print(case, entry, flush=True))
    manifest = []
    for suite in (previous, acceptance_fixtures()):
        rows = []
        for name, filename, data, *expect in suite:
            (directory / f"{name}.bin").write_bytes(data)
            rows.append([name, filename, sha256(data).hexdigest(), *expect])
        manifest.append(rows)
    (directory / "fixtures.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")


def tokens(text):
    return " ".join(normalize("NFC", text).split())


def error_rate(expected, actual):
    row = list(range(len(actual) + 1))
    for index, expected_item in enumerate(expected, 1):
        following = [index]
        for offset, actual_item in enumerate(actual, 1):
            following.append(min(row[offset] + 1, following[-1] + 1,
                                 row[offset - 1] + (actual_item != expected_item)))
        row = following
    return row[-1] / len(expected) if expected else None


def ocr_case(case, filename, data, references, facts, ocr_pages):
    result = process_document(filename, data)
    comparisons = []
    for reference, actual, expected, report in zip(references, result.pages, facts, result.report, strict=True):
        left, right = tokens(reference), tokens(actual)
        comparisons.append({"reference": reference, "actual": actual, "page_report": report,
                            "cer": error_rate(left, right), "wer": error_rate(left.split(), right.split()),
                            "facts": {fact: fact in right for fact in expected}})
    chunks = [vars(chunk) for chunk in result.chunks]
    checks = {"ocr_activation": [row["page"] for row in result.report if row["method"] == "Tesseract"] == ocr_pages,
              "trusted_provenance": all(all(status == "ok" for _, _, status in chunk["origins"]) for chunk in chunks)}
    if case == "ocr-partial-unreadable":
        checks["warning_and_clean_pages"] = (bool(result.report[1]["warning"]) and
                                              {chunk["page"] for chunk in chunks} == {1, 3} and
                                              "PREVIEW-913" not in result.text)
    elif case == "ocr-table":
        checks["table_association_or_quarantine"] = (
            any("Tùng | 32" in chunk["text"] and "Trúc | 64" in chunk["text"] for chunk in chunks)
            or (bool(result.report[0]["warning"]) and not chunks)
        )
    else:
        checks["critical_facts"] = all(all(row["facts"].values()) for row in comparisons)
        checks["trusted_page_coverage"] = {chunk["page"] for chunk in chunks} == set(range(1, len(references) + 1))
    return {"fixture": filename, "fixture_sha256": sha256(data).hexdigest(), "pages": comparisons,
            "chunks": chunks, "checks": checks, "extracted_text": result.text}


def publication(client, work, payload, filename, data, question, fact, expected_page):
    did, mid = payload["id"], payload["memory_id"]
    detail = client.get(f"/api/developer/documents/{did}").json()
    rows = client.get("/api/developer/chunks", params={"memory_id": mid}).json()["items"]
    index = [client.get(f"/api/developer/chunks/{row['id']}").json() for row in rows]
    client.post(f"/api/memory/{mid}/snapshot").raise_for_status()
    snapshot = client.get(f"/api/memory/{mid}/snapshot").json()
    key = {detail["processing_key"]}
    terms = search_terms(question)
    _, keyword = MemoryRepository(work.repository).recall(terms, key)
    hybrid, status = work.semantic.recall(question, terms, key)
    reply = turn(client, conversation(client, filename), question, document_id=did)["response"]
    checks = {"original": client.get(detail["original_url"]).content == data,
              "metadata": detail["revision"] == 1 and detail["content_sha256"] == sha256(data).hexdigest(),
              "snapshot": snapshot["document"]["processing_key"] == detail["processing_key"] and
                          snapshot["content"]["extracted_text"] == detail["extracted_text"],
              "index": bool(index) and all(row["fts_indexed"] and row["vector_present"] for row in index),
              "keyword": any(fact in row["text"] for row in keyword),
              "hybrid": status["mode"] == "hybrid" and any(fact in row["text"] and row.get("semantic_rank") for row in hybrid),
              "answer": fact in reply.get("answer", "") and any(
                  source.get("page") == expected_page and fact in source["excerpt"] for source in reply.get("sources", []))}
    return {"fixture_sha256": sha256(data).hexdigest(), "checks": checks, "document": detail, "index": index,
            "snapshot": snapshot, "keyword": keyword, "hybrid": hybrid, "reply": reply}


def acceptance(previous, extra, record):
    for row in extra:
        record(row[0], ocr_case(*row))
    scan = next(row for row in extra if row[0] == "ocr-eng")
    doc = next((row for row in previous if row[0] == "doc-conversion"), None)
    if doc is None:
        return
    with scratch() as folder, patch.object(tempfile, "tempdir", folder), patch.dict(
        os.environ, {"CHATBOX_DATA_DIR": folder, "CHATBOX_SECURE_COOKIE": "1", "CHATBOX_DEVELOPER_INSPECTOR": "1"}
    ):
        with client_for(app) as a, closing(client_for(app)) as b:
            alpha = account(a, "phase07b-alpha", "Synthetic-OCR-DOC-Alpha")
            beta = account(b, "phase07b-beta", "Synthetic-OCR-DOC-Beta")
            doc_name, doc_bytes = doc[1:3]

            def upload_doc(client):
                start = perf_counter()
                response = client.post("/api/documents", files={"document": (doc_name, doc_bytes)})
                response.raise_for_status()
                return response.json(), perf_counter() - start

            with ThreadPoolExecutor(max_workers=2) as pool:
                first, second = pool.map(upload_doc, (a, b))
            scan_response = a.post("/api/documents", files={"document": scan[1:3]})
            scan_response.raise_for_status()
            await_index(a, timeout=90)
            await_index(b, timeout=90)
            work = app.state.accounts.get(alpha["id"])
            doc_result = publication(a, work, first[0], doc_name, doc_bytes,
                                     "GPA tối thiểu của học bổng Sao Bắc là bao nhiêu?", "3.65", None)
            doc_result["concurrent_upload_seconds"] = [first[1], second[1]]
            doc_result["checks"]["parallel_owner_isolation"] = (
                a.get(f"/api/attachments/{second[0]['id']}").status_code == 404 and
                b.get(f"/api/attachments/{first[0]['id']}").status_code == 404 and
                app.state.accounts.get(beta["id"]).repository.uploads != work.repository.uploads)
            doc_result["checks"]["temporary_cleanup"] = not list(Path(folder).glob("chatbox-doc-*"))
            record("doc-knowledge", doc_result)
            record("ocr-knowledge", publication(a, work, scan_response.json(), scan[1], scan[2],
                                                "What is the Orchid warehouse code?", "EN-936", 1))


def conversion_timeout(doc):
    observed = {}

    def run_with_short_deadline(arguments, **kwargs):
        observed["configured_seconds"] = kwargs["timeout"]
        observed["headless"] = "--headless" in arguments
        kwargs["timeout"] = 0.001
        try:
            return subprocess.run(arguments, **kwargs)
        except subprocess.TimeoutExpired:
            observed["real_child_timed_out"] = True
            raise

    probe = SimpleNamespace(run=run_with_short_deadline, SubprocessError=subprocess.SubprocessError,
                            CREATE_NO_WINDOW=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    message = None
    with scratch() as folder, patch.object(tempfile, "tempdir", folder), patch.object(word_reader, "subprocess", probe):
        try:
            word_reader.read_legacy_doc(doc[2])
        except ValueError as error:
            message = str(error)
        return {"fixture": doc[1], "fixture_sha256": sha256(doc[2]).hexdigest(),
                "execution": "real LibreOffice child with injected 1 ms subprocess deadline",
                "observed": observed, "error": message,
                "checks": {"default_deadline": observed.get("configured_seconds") == 60,
                           "headless": observed.get("headless") is True,
                           "handled_timeout": observed.get("real_child_timed_out") is True and message is not None,
                           "temporary_cleanup": not list(Path(folder).glob("chatbox-doc-*"))}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("freeze", "before", "after"))
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    directory = args.directory.resolve()
    if args.command == "freeze":
        freeze(directory)
    else:
        previous, extra = read_frozen(directory)
        cases = {}
        path = directory / f"{args.command}.json"

        def save(case, entry):
            entry["failure_reason"] = [key for key, passed in entry.get("checks", {}).items() if not passed]
            entry["status"] = "BLOCKED" if entry.get("blocker_reason") else "FAIL" if entry["failure_reason"] else "PASS"
            cases[case] = entry
            path.write_text(json.dumps(cases, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(case, entry["status"], entry["failure_reason"], flush=True)

        phase07(save, previous)
        acceptance(previous, extra, save)
        if doc := next((row for row in previous if row[0] == "doc-conversion"), None):
            save("doc-timeout", conversion_timeout(doc))
