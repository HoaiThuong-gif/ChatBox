"""Acceptance probes for live upload formats and filename classification."""

import argparse
from io import BytesIO
import os
from pathlib import Path
from uuid import uuid4

from docx import Document
import pymupdf

from run_e2e import api, capture_turn, isolated_client, wait_ready, write_json
from app.services.ollama_service import OllamaService
from app.services.rules import AppliedRules, normalize
from app.services.word_reader import find_libreoffice
from final_benchmark import command
from phase02_support import account
from run_baseline import conversation, upload


def files():
    rows = {}
    row = "Tram An Lac co ma bien nhan MC-872."
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((50, 70), row)
        rows["bien-nhan.pdf"] = (doc.tobytes(), "MC-872", "Ma bien nhan Tram An Lac la gi?")
    rows["bien-nhan.md"] = (
        "Trạm Hòa Sơn có mã biên nhận MM-291.".encode(), "MM-291", "Mã biên nhận Trạm Hòa Sơn là gì?"
    )
    for suffix in ("docx", "doc"):
        doc = Document()
        label, code = ("Thanh Do", "MD-652") if suffix == "docx" else ("Dong Lac", "MD-317")
        doc.add_paragraph(f"Tram {label} co ma bien nhan {code}.")
        data = BytesIO()
        doc.save(data)
        question = f"Ma bien nhan Tram {label} la gi?"
        if suffix == "docx":
            rows["bien-nhan.docx"] = (data.getvalue(), code, question)
        elif converter := find_libreoffice():
            directory = Path(os.environ["CHATBOX_DATA_DIR"]) / "converter"
            directory.mkdir()
            source = directory / "bien-nhan-legacy.docx"
            source.write_bytes(data.getvalue())
            result = command(str(converter), "-env:UserInstallation=" + (source.parent / "profile").as_uri(),
                             "--headless", "--convert-to", "doc:MS Word 97", "--outdir", str(directory), str(source))
            converted = source.with_suffix(".doc")
            if converted.exists():
                rows[converted.name] = (converted.read_bytes(), code, question)
            else:
                rows["bien-nhan-legacy.doc"] = {"status": "BLOCKED", "conversion": result}
        else:
            rows["bien-nhan-legacy.doc"] = {"status": "BLOCKED", "reason": "LibreOffice converter unavailable"}
    return rows


def inspect_formats():
    rows = {}
    with isolated_client() as client:
        for name, data in files().items():
            if isinstance(data, dict):
                rows[name] = data
                continue
            content, anchor, question = data
            account(client, "format-" + uuid4().hex[:10], uuid4().hex)
            document = upload(client, name, content)
            detail = api(client, f"/api/developer/documents/{document['id']}")
            if detail.get("extraction_warning"):
                rows[name] = {"status": "BLOCKED", "document": detail}
                continue
            try:
                ready = wait_ready(client)
            except RuntimeError as error:
                rows[name] = {"status": "FAIL", "document": detail, "error": str(error)}
                continue
            lookup = capture_turn(client, conversation(client, name), question, "auto", document["id"])
            answer = lookup["response"]
            evidence = answer.get("sources", [])
            checks = {"processed": anchor in detail["extracted_text"] and not detail.get("extraction_warning"),
                      "retrieved": lookup["http"] == 200 and anchor in answer.get("answer", ""),
                      "citation": bool(evidence) and all(s["document_id"] == document["id"]
                           and s["document_revision"] == document["revision"] for s in evidence)
                           and any(anchor in (s.get("quote") or "") for s in evidence)}
            rows[name] = {"status": "PASS" if all(checks.values()) else "FAIL", "checks": checks,
                          "document": detail, "readiness": ready, "turn": lookup}
    return rows


def classify():
    rows = []
    checks = [
        ("học phí", "Mộc Lan.md", "different"), ("phí nội bộ", "bang-phi-thu.md", "different"),
        ("học phí", "bang_hoc_phi.md", "match"), ("học phí 240 nghìn", "bang_hoc_phi.md", "different"),
        ("học phí 240 nghìn", "hoc-phi-240-nghin.md", "match"), ("mã học bổng", "hoc-bong-SB926.md", "match"),
        ("Mộc Lan", "Mộc Lan.md", "match"), ("phí nội bộ", "phi-noi-bo-4000.md", "match"),
        ("ngày hết hạn thẻ", "ngay_bat_dau_the.md", "different"),
    ]
    for topic, filename, expected in checks:
        policy = AppliedRules(1, [{"id": 1, "value": normalize(topic), "original": topic, "kind": "block_topic"}])
        decision, = policy.decisions(OllamaService(), filename, "block_topic", stage="output",
                                     payload="citation_filename")
        rows.append({"topic": topic, "filename": filename, "expected": expected,
                     "verdict": decision.verdict, "reason": decision.reason,
                     "status": "PASS" if decision.verdict == expected else "FAIL"})
    return rows


def main(out):
    data = {"formats": inspect_formats()}
    write_json(out, data)
    data["classifier"] = classify()
    write_json(out, data)
    return all(r["status"] != "FAIL" for r in [*data["formats"].values(), *data["classifier"]])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    raise SystemExit(0 if main(parser.parse_args().output) else 1)
