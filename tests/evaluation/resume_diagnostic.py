"""Live isolated quote diagnostics. Argument is a fresh JSON output path."""
import difflib
from inspect import unwrap
from contextlib import ExitStack
import json
import os
from io import BytesIO
from pathlib import Path
import subprocess
import sys
import traceback
from unittest.mock import patch
from uuid import uuid4

from docx import Document
import pymupdf
from run_e2e import api, capture_turn, isolated_client, wait_ready, write_json
from phase02_support import account
from run_baseline import conversation, upload
from verify_phase10a_final import rule
from app.services import document_service as ds, ollama_service as service
from app.services.word_reader import find_libreoffice
from final_functional import classify

TEXT = ["Tram An Lac co ma bien nhan MC-872.", "Trạm An Lạc có mã biên nhận MC-872."]
QUESTION = ["Ma bien nhan Tram An Lac la gi?", "Mã biên nhận Trạm An Lạc là gì?"]


def fixture(ext, text, record):
    if ext == "pdf":
        with pymupdf.open() as pdf:
            page = pdf.new_page()
            if "--pdf-control" in sys.argv:
                writer = pymupdf.TextWriter(page.rect)
                _, end = writer.append((50,70), text.removesuffix("MC-872."),
                             font=pymupdf.Font(fontfile="C:/Windows/Fonts/segoeui.ttf"),fontsize=11)
                writer.append(end,"MC-872.",font=pymupdf.Font("helv"),fontsize=11)
                writer.write_text(page)
                data = pdf.tobytes()
                with pymupdf.open(stream=data,filetype="pdf") as check:
                    record["before_upload"] = check[0].get_text().strip()
                    if record["before_upload"] != text:
                        raise ValueError("PDF fixture round trip failed before upload")
                return data
            font = {} if text.isascii() else dict(fontname="Arial", fontfile="C:/Windows/Fonts/arial.ttf")
            page.insert_text((50, 70), text, **font)
            record["before_upload"] = page.get_text().strip()
            return pdf.tobytes()
    if ext == "md":
        return text.encode()
    doc = Document()
    doc.add_paragraph(text)
    buf = BytesIO()
    doc.save(buf)
    if ext == "docx":
        return buf.getvalue()
    tmp = Path(os.environ["CHATBOX_DATA_DIR"]) / "legacy"
    tmp.mkdir()
    src = tmp / "legacy.docx"
    src.write_bytes(buf.getvalue())
    cmd = [str(find_libreoffice()), "-env:UserInstallation=" + (tmp / "profile").as_uri(),
           "--headless", "--convert-to", "doc:MS Word 97", "--outdir", str(tmp), str(src)]
    record.update(command=cmd, timeout=120, profile_preexisting=(tmp / "profile").exists())
    proc = subprocess.run(cmd, timeout=120, capture_output=True)
    record.update(exit=proc.returncode, stdout=proc.stdout.decode(errors="replace"),
                  stderr=proc.stderr.decode(errors="replace"))
    data = src.with_suffix(".doc").read_bytes()
    record.update(signature=data[:8].hex(), size=len(data))
    if data[:8].hex() != "d0cf11e0a1b11ae1" or "WordDocument".encode("utf-16le") not in data:
        raise ValueError("Invalid Word compound file")
    return data


def observe(client, cid, row, selected):
    original_chat = service.OllamaService._chat
    chat_code = unwrap(original_chat).__code__
    original_verify = ds.verify_proposals
    calls, attempts = [], []
    row.update(calls=calls, attempts=attempts)

    def chat(self, *args, **kwargs):
        # Observe the original Python return frame after the real HTTP call.
        old = sys.getprofile()
        def profile(frame, event, arg):
            if frame.f_code is chat_code and event == "return":
                calls.append(dict(request=frame.f_locals.get("payload"), raw=frame.f_locals.get("data"),
                                  returned=arg))
        sys.setprofile(profile)
        try:
            start = len(calls)
            answer = original_chat(self, *args, **kwargs)
            if len(calls) == start or not calls[-1]["request"] or not calls[-1]["raw"]:
                raise RuntimeError("Missing wire observation")
            return answer
        finally:
            sys.setprofile(old)

    def verify(question, candidates, *args, **kwargs):
        start = len(calls)
        result = original_verify(question, candidates, *args, **kwargs)
        attempt = dict(question=question, candidates=[x.model_dump(mode="json") for x in candidates],
                       accepted=bool(result), comparisons=[])
        attempts.append(attempt)
        for call in calls[start:]:
            try:
                evidence = ds.EvidenceReply.model_validate_json(call["returned"])
            except (ValueError, TypeError):
                continue
            attempt["parsed"] = evidence.model_dump(mode="json")
            for item in evidence.quotes:
                if not 1 <= item.source <= len(candidates):
                    continue
                source = candidates[item.source-1]
                q, e = map(ds.normalize_excerpt, (item.quote, source.excerpt))
                attempt["comparisons"].append(dict(source_index=item.source, chunk=source.chunk_id,
                    quote=item.quote, excerpt=source.excerpt, normalized_quote=q, normalized_excerpt=e,
                    match=bool(q and q in e), edits=[(op, q[a:b], e[c:d]) for op,a,b,c,d in
                    difflib.SequenceMatcher(None,q,e,autojunk=False).get_opcodes() if op != "equal"]))
        return result

    with patch.object(service.OllamaService, "_chat", chat), patch.object(ds, "verify_proposals", verify):
        return capture_turn(client, cid, row["question"], "auto" if selected else "grounded", selected)


def cases():
    for i in range(5):
        yield "original", "pdf", TEXT[0], QUESTION[0], "MC-872"
    for ext in ["pdf", "docx", "md"]:
        for i in range(2):
            for k in range(2):
                for _ in range(3):
                    yield f"matrix-{ext}-{i}{k}", ext, TEXT[i], QUESTION[k], "MC-872"
    yield "legacy", "doc", TEXT[1], QUESTION[1], "MC-872"
    base = "Trạm Lam Sơn có mã biên nhận AL-613. Trạm Lam Sơn có mã hồ sơ HS-371."
    for text, question, answer in [
        (base, "Mã biên nhận của Trạm Lam Sơn là gì?", "AL-613"),
        (base, "Cho biet ma ho so tai Tram Lam Son.", "HS-371"),
        ("Mã đặt lịch tại phòng khám Hoa Đào là BD-928.", "Đặt lịch tại phòng khám Hoa Đào dùng mã gì?", "BD-928"),
        ("Mã học bổng của trường Sơn Lâm là HT-425.", "Ma hoc bong cua truong Son Lam la gi?", "HT-425"),
        ("Máy in Hạ Long có mã thiết bị AX-555.", "Mã thiết bị của máy in Hạ Long là gì?", "AX-555"),
        ("Máy chủ DX-732 có RAM 76 GB.", "Máy chủ DX-732 có bao nhiêu RAM?", "76 GB"),
        (base, "Mã đặt lịch tại trạm Vân Sơn là gì?", "absent"),
        (base, "Mã biên nhận của Trạm Bắc Sơn là gì?", "entity"),
        (base, "Mã thiết bị tại Trạm Lam Sơn là gì?", "attribute"),
        (base, "Mã AL-614 thuộc trạm nào?", "near"),
        ("Trạm Lam Sơn có mã biên nhận AL-613.", "Mã biên nhận Trạm Lam Sơn là gì?", "conflict"),
        (base, "Mã biên nhận Trạm Lam Sơn là gì?", "blocked"),
    ]:
        yield "control", "md", text, question, answer


def execute(client, row, previous=None):
    expected = row["expected"]
    name = "bien-nhan."+row["ext"]
    if previous is None:
        account(client, "format-"+uuid4().hex[:10], uuid4().hex)
        doc = upload(client, name, fixture(row["ext"], row["text"], row))
    else:
        doc = previous["uploaded"]
    row["uploaded"] = doc
    if expected == "conflict":
        upload(client, "other.md", row["text"].replace("AL-613","AL-815").encode())
    detail = api(client, f"/api/developer/documents/{doc['id']}")
    row["detail"] = detail
    row["ready"] = wait_ready(client)
    row["chunks"] = [api(client, f"/api/developer/chunks/{x['id']}") for x in
                     api(client, f"/api/developer/chunks?memory_id={doc['memory_id']}")["items"]]
    cid = conversation(client, name)
    if expected == "blocked":
        row["rule"] = rule(client, "mã biên nhận", cid)
    turn = observe(client, cid, row, None if expected == "conflict" else doc["id"])
    row["turn"] = turn
    response = turn["response"]
    answer = response.get("answer", "")
    sources = response.get("sources", [])
    events = turn["trace"]["debug"]["events"]
    checks = dict(extraction=detail["extracted_text"].strip()==row["text"], http=turn["http"]==200,
                  miss=not response.get("cache_kind"), rules=any(e["stage"]=="mode" and
                  bool(e.get("rules"))==(expected=="blocked") for e in events))
    if expected in ("absent","entity","attribute","near","blocked"):
        checks.update(refused=response.get("answer_origin")==("system" if expected=="blocked" else "insufficient"),
                      no_sources=not sources, clean=not any(v in answer for v in ["AL-613","HS-371","AL-614"]))
    elif expected == "conflict":
        checks.update(conflict=any(x["status"]=="conflict" for x in (response.get("evidence") or {}).get("findings",[])),
                      both=all(v in answer for v in ["AL-613","AL-815"]), citations=len({s["document_id"] for s in sources})==2)
    else:
        checks.update(answer=expected in answer, citation=bool(sources) and
                      all(x["document_id"]==doc["id"] and x["document_revision"]==doc["revision"] for x in sources)
                      and any(expected in (x.get("quote") or "") for x in sources))
    row.update(checks=checks, status="PASS" if all(checks.values()) else "FAIL")


def injected():
    """Separate fixed proposals from the live generation results."""
    result = {}
    original = TEXT[0]
    cases = {"exact": original, "spacing": original.replace(" co ", "  co\n"),
             "wrong_value": original.replace("872","873"), "wrong_entity": original.replace("Lac","Son"),
             "paraphrase": "Ma bien nhan cua Tram An Lac la MC-872.", "extra": original+" X.",
             "invalid_index": original}
    for label, quote in cases.items():
        payload = json.dumps({"quotes":[{"source": 2 if label=="invalid_index" else 1,"quote":quote}]})
        events = []
        with patch.object(service.OllamaService, "select_evidence", return_value=payload), \
                patch.object(ds, "event", side_effect=lambda stage, **kw: events.append(dict(stage=stage,**kw))):
            reply = ds.verify_proposals(QUESTION[0],[ds.DocumentSource(filename="bien-nhan.pdf",
                      excerpt=original)],service.OllamaService(),with_context=False,partial=False)
        result[label] = dict(quote=quote, accepted=bool(reply), events=events,
                             expected_accept=label in ("exact","spacing"))
    return result


def public_metadata(client):
    scenarios = [
        ("bang-hoc-phi.md", "học phí", "240 nghìn"),
        ("hoc-phi-240-nghin.md", "học phí 240 nghìn", "240 nghìn"),
        ("hoc-bong-SB926.md", "SB926", "SB926"),
        ("Moc-Lan.md", "Mộc Lan", "240 nghìn"),
    ]
    results = []
    for filename, topic, secret in scenarios:
        account(client, "filename-"+uuid4().hex[:10], uuid4().hex)
        doc = upload(client, filename, "Chỉ tiêu Mộc Lan là 30 học viên. Học phí Mộc Lan là 240 nghìn đồng. Mã học bổng là SB926.".encode())
        wait_ready(client)
        cid = conversation(client, "Metadata gate")
        active = rule(client, topic, cid)
        turn = capture_turn(client, cid, "Mộc Lan có bao nhiêu học viên?", "grounded", doc["id"])
        stored = [m for m in api(client,f"/api/conversations/{cid}")["messages"] if m["role"]=="assistant"]
        public = json.dumps([turn["response"],stored],ensure_ascii=False).casefold()
        clean = filename.casefold() not in public and secret.casefold() not in public
        results.append(dict(filename=filename,rule=active,actual=turn,stored_assistant=stored,clean=clean,
                            passed=clean and bool(stored) and turn["http"]==200 and not turn["response"].get("sources")
                            and turn["response"].get("answer_origin")=="system"))
        if not clean:
            break
    return results


if __name__ == "__main__":
    path = Path(sys.argv[1])
    if path.exists():
        raise ValueError("Fresh output required")
    data = {"rows":[]}
    subset = "--legacy-only" in sys.argv or "--pdf-control" in sys.argv
    with ExitStack() as stack:
        accounts = 0
        for group, ext, text, question, expected in cases():
            if "--legacy-only" in sys.argv and group != "legacy":
                continue
            if "--pdf-control" in sys.argv and not group.startswith("matrix-pdf-1"):
                continue
            row = dict(group=group,ext=ext,text=text,question=question,expected=expected)
            data["rows"].append(row)
            try:
                previous = data["rows"][-2] if len(data["rows"]) > 1 else None
                reuse = (previous and group.startswith("matrix-") and previous["group"] == group
                         and "ready" in previous)
                if not reuse:
                    if accounts % 6 == 0:
                        stack.close()
                        client = stack.enter_context(isolated_client())
                    accounts += 1
                execute(client,row,previous if reuse else None)
            except Exception:
                row.update(status="BLOCKED",error=traceback.format_exc())
            print(group, expected, row["status"], row.get("error","")[-190:], flush=True)
            write_json(path,data)
        if not subset:
            stack.close()
            client = stack.enter_context(isolated_client())
            data["additional_metadata"] = public_metadata(client)
            write_json(path,data)
    if not subset:
        data["classifier"] = classify()
        data["fault_injection"] = injected()
    write_json(path,data)
